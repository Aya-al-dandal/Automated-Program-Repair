"""S1 - Repository Input and Preparation.

The stage inspects a local Git checkout (read-only) and publishes one
artefact, the repository manifest. Later stages read the manifest instead
of asking Git again.

Input
-----
S1 has no dependencies, so StageContext.inputs is empty. The shared
contracts do not define yet which input a job carries, so the checkout
location reaches the stage through its constructor: repository_locator
maps a job id to the path of a checkout that already exists. Fetching a
repository from a remote belongs to the sandbox and is not done here.

Output
------
One artefact named "repository_manifest.json" (application/json), written
through the ArtefactStore with the job, stage and iteration of the
context. A stage that depends on S1 receives it under the input key
"S1.repository_manifest.json" and reads it with decode_manifest().

The manifest is deterministic: the same checkout always gives the same
bytes, so running the stage again for the same job is safe.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from apr.contracts.artefact_store import ArtefactStore
from apr.contracts.errors import (
    PermanentStageError,
    StageError,
    TransientStageError,
)
from apr.contracts.ids import JobId
from apr.contracts.stages import StageContext, StageResult
from apr.repository.intake import (
    GitRunner,
    RepositoryInspection,
    inspect_repository,
)

MANIFEST_NAME = "repository_manifest.json"
MANIFEST_MEDIA_TYPE = "application/json"
MANIFEST_SCHEMA_VERSION = 1

RepositoryLocator = Callable[[JobId], "str | Path"]


def encode_manifest(inspection: RepositoryInspection) -> bytes:
    """Return the manifest bytes for an inspection."""
    if not isinstance(inspection, RepositoryInspection):
        raise TypeError("inspection must be a RepositoryInspection")

    document = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        **inspection.to_dict(),
        "file_count": inspection.file_count,
        "python_file_count": len(inspection.python_files),
        "total_size_bytes": inspection.total_size_bytes,
    }

    return json.dumps(document, sort_keys=True, indent=2).encode("utf-8")


def decode_manifest(content: bytes) -> RepositoryInspection:
    """Rebuild the inspection from manifest bytes.

    Raises PermanentStageError when the content is not a valid manifest,
    because reading the same bytes again cannot help.
    """
    if not isinstance(content, (bytes, bytearray)):
        raise TypeError("content must be bytes")

    try:
        document = json.loads(bytes(content).decode("utf-8"))
    except ValueError as exc:
        raise PermanentStageError(
            f"Repository manifest is not valid JSON: {exc}"
        ) from exc

    if not isinstance(document, dict):
        raise PermanentStageError("Repository manifest must be a JSON object")

    version = document.get("schema_version")

    if version != MANIFEST_SCHEMA_VERSION:
        raise PermanentStageError(
            f"Unsupported repository manifest schema version: {version!r}"
        )

    try:
        return RepositoryInspection.from_dict(document)
    except (KeyError, TypeError, ValueError) as exc:
        raise PermanentStageError(
            f"Repository manifest is malformed: {exc!r}"
        ) from exc


class RepositoryPreparationStage:
    """Pipeline stage S1."""

    def __init__(
        self,
        *,
        artefact_store: ArtefactStore,
        repository_locator: RepositoryLocator,
        max_files: int = 10_000,
        max_file_bytes: int = 2_000_000,
        git_runner: GitRunner | None = None,
    ) -> None:
        if not isinstance(artefact_store, ArtefactStore):
            raise TypeError("artefact_store must implement ArtefactStore")

        if not callable(repository_locator):
            raise TypeError("repository_locator must be callable")

        for name, value in (
            ("max_files", max_files),
            ("max_file_bytes", max_file_bytes),
        ):
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 1
            ):
                raise ValueError(f"{name} must be a positive integer")

        if git_runner is not None and not callable(git_runner):
            raise TypeError("git_runner must be callable or None")

        self._artefact_store = artefact_store
        self._repository_locator = repository_locator
        self._max_files = max_files
        self._max_file_bytes = max_file_bytes
        self._git_runner = git_runner

    def run(self, context: StageContext) -> StageResult:
        """Inspect the checkout of the job and publish its manifest."""
        if not isinstance(context, StageContext):
            raise TypeError("context must be a StageContext")

        inspection = inspect_repository(
            self._locate(context.job_id),
            max_files=self._max_files,
            max_file_bytes=self._max_file_bytes,
            git_runner=self._git_runner,
        )

        try:
            manifest = self._artefact_store.write(
                job_id=context.job_id,
                stage_id=context.stage_id,
                name=MANIFEST_NAME,
                iteration=context.iteration,
                content=encode_manifest(inspection),
                media_type=MANIFEST_MEDIA_TYPE,
            )
        except OSError as exc:
            raise TransientStageError(
                f"Could not store the repository manifest: {exc}"
            ) from exc

        return StageResult(outputs=(manifest,))

    def _locate(self, job_id: JobId) -> Path:
        try:
            location = self._repository_locator(job_id)
        except StageError:
            raise
        except Exception as exc:
            raise PermanentStageError(
                f"Could not locate the repository of job {job_id!r}: {exc}"
            ) from exc

        if not isinstance(location, (str, Path)) or not str(location).strip():
            raise PermanentStageError(
                f"No repository location is known for job {job_id!r}"
            )

        return Path(location)
