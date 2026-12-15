"""Stage S16: patch application.

Applies the candidate patch of S15 to a clean copy of the repository of the
job and publishes the outcome and, when the patch was applied, the patched
copy as an archive.  The checkout itself is only read.

No branch contains S15 yet, so the format of its artefact is not agreed.
The stage therefore reads the patch through two constructor arguments: the
input key and a decoder.  Their defaults are a proposal (see
docs/S16_PATCH_APPLICATION.md); when the S15 format is final, only these two
arguments change.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from apr.contracts.artefact_store import ArtefactStore
from apr.contracts.errors import PermanentStageError, StageError, TransientStageError
from apr.contracts.ids import JobId
from apr.contracts.stages import StageContext, StageResult
from apr.repository.intake import GitRunner, inspect_repository
from apr.repository.patch_application import PatchApplication, apply_to_clean_copy

PATCH_NAME = "candidate_patch.json"
PATCH_INPUT_KEY = f"S15.{PATCH_NAME}"
PATCH_MEDIA_TYPE = "application/json"
PATCH_SCHEMA_VERSION = 1
APPLICATION_NAME = "patch_application.json"
APPLICATION_MEDIA_TYPE = "application/json"
APPLICATION_SCHEMA_VERSION = 1
COPY_NAME = "patched_copy.tar"
COPY_MEDIA_TYPE = "application/x-tar"

RepositoryLocator = Callable[[JobId], "str | Path"]


@dataclass(frozen=True, slots=True)
class CandidatePatch:
    """What S16 needs from S15: a unified diff and, when known, the commit
    it was written for."""

    diff: str
    repository_head: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.diff, str):
            raise ValueError("diff must be a string")
        if self.repository_head is not None and (
            not isinstance(self.repository_head, str) or not self.repository_head
        ):
            raise ValueError("repository_head must be a non-empty string or null")


PatchDecoder = Callable[[bytes], CandidatePatch]


def encode_candidate_patch(patch: CandidatePatch) -> bytes:
    """Return the proposed S15 artefact bytes for a candidate patch."""
    if not isinstance(patch, CandidatePatch):
        raise TypeError("patch must be a CandidatePatch")

    document = {
        "schema_version": PATCH_SCHEMA_VERSION,
        "repository_head": patch.repository_head,
        "diff": patch.diff,
    }

    return json.dumps(document, sort_keys=True, indent=2).encode("utf-8")


def decode_candidate_patch(content: bytes) -> CandidatePatch:
    """Read a candidate patch in the proposed S15 format."""
    document = _load(content, "Candidate patch", PATCH_SCHEMA_VERSION)

    try:
        return CandidatePatch(document["diff"], document.get("repository_head"))
    except (KeyError, TypeError, ValueError) as exc:
        raise PermanentStageError(f"Candidate patch is malformed: {exc!r}") from exc


def encode_application(application: PatchApplication) -> bytes:
    """Return the artefact bytes for a patch application."""
    if not isinstance(application, PatchApplication):
        raise TypeError("application must be a PatchApplication")

    document = {"schema_version": APPLICATION_SCHEMA_VERSION, **application.to_dict()}

    return json.dumps(document, sort_keys=True, indent=2).encode("utf-8")


def decode_application(content: bytes) -> PatchApplication:
    """Rebuild a patch application from artefact bytes."""
    document = _load(content, "Patch application", APPLICATION_SCHEMA_VERSION)

    try:
        return PatchApplication.from_dict(document)
    except (KeyError, TypeError, ValueError) as exc:
        raise PermanentStageError(f"Patch application is malformed: {exc!r}") from exc


def _load(content: bytes, what: str, version: int) -> dict:
    if not isinstance(content, (bytes, bytearray)):
        raise TypeError("content must be bytes")

    try:
        document = json.loads(bytes(content).decode("utf-8"))
    except ValueError as exc:
        raise PermanentStageError(f"{what} is not valid JSON: {exc}") from exc

    if not isinstance(document, dict):
        raise PermanentStageError(f"{what} must be a JSON object")

    if document.get("schema_version") != version:
        raise PermanentStageError(
            f"Unsupported {what.lower()} schema version: {document.get('schema_version')!r}"
        )

    return document


class PatchApplicationStage:
    """Pipeline stage S16."""

    def __init__(
        self,
        *,
        artefact_store: ArtefactStore,
        repository_locator: RepositoryLocator,
        patch_input_key: str = PATCH_INPUT_KEY,
        patch_decoder: PatchDecoder = decode_candidate_patch,
        max_files: int = 10_000,
        max_file_bytes: int = 2_000_000,
        git_runner: GitRunner | None = None,
    ) -> None:
        if not isinstance(artefact_store, ArtefactStore):
            raise TypeError("artefact_store must implement ArtefactStore")

        if not callable(repository_locator):
            raise TypeError("repository_locator must be callable")

        if not isinstance(patch_input_key, str) or not patch_input_key:
            raise TypeError("patch_input_key must be a non-empty string")

        if not callable(patch_decoder):
            raise TypeError("patch_decoder must be callable")

        for name, value in (("max_files", max_files), ("max_file_bytes", max_file_bytes)):
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")

        if git_runner is not None and not callable(git_runner):
            raise TypeError("git_runner must be callable or None")

        self._artefact_store = artefact_store
        self._repository_locator = repository_locator
        self._patch_input_key = patch_input_key
        self._patch_decoder = patch_decoder
        self._max_files = max_files
        self._max_file_bytes = max_file_bytes
        self._git_runner = git_runner

    def run(self, context: StageContext) -> StageResult:
        """Apply the candidate patch of the job to a clean copy."""
        if not isinstance(context, StageContext):
            raise TypeError("context must be a StageContext")

        patch = self._decode(self._read_patch(context))
        inspection = inspect_repository(
            self._locate(context.job_id),
            max_files=self._max_files,
            max_file_bytes=self._max_file_bytes,
            git_runner=self._git_runner,
        )

        if patch.repository_head is not None and patch.repository_head != inspection.head_commit:
            raise PermanentStageError(
                "The candidate patch was written for commit "
                f"{patch.repository_head!r}, but the repository is at {inspection.head_commit!r}"
            )

        application, archive = apply_to_clean_copy(inspection, patch.diff)

        # The copy is stored first, so a published outcome never names a copy
        # that does not exist.
        outputs = []
        documents = [(APPLICATION_NAME, encode_application(application), APPLICATION_MEDIA_TYPE)]

        if archive is not None:
            documents.insert(0, (COPY_NAME, archive, COPY_MEDIA_TYPE))

        for name, content, media_type in documents:
            try:
                outputs.append(
                    self._artefact_store.write(
                        job_id=context.job_id,
                        stage_id=context.stage_id,
                        name=name,
                        iteration=context.iteration,
                        content=content,
                        media_type=media_type,
                    )
                )
            except OSError as exc:
                raise TransientStageError(f"Could not store {name}: {exc}") from exc

        return StageResult(outputs=tuple(reversed(outputs)))

    def _decode(self, content: bytes) -> CandidatePatch:
        try:
            patch = self._patch_decoder(content)
        except StageError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise PermanentStageError(f"The candidate patch could not be read: {exc!r}") from exc

        if not isinstance(patch, CandidatePatch):
            raise PermanentStageError("The patch decoder did not return a CandidatePatch")

        return patch

    def _read_patch(self, context: StageContext) -> bytes:
        key = self._patch_input_key
        reference = context.inputs.get(key)

        if reference is None:
            raise PermanentStageError(f"Required input {key!r} is missing")

        try:
            return self._artefact_store.read(reference)
        except FileNotFoundError as exc:
            raise PermanentStageError(f"Input {key!r} does not exist in the store") from exc
        except OSError as exc:
            raise TransientStageError(f"Could not read input {key!r}: {exc}") from exc
        except ValueError as exc:
            raise PermanentStageError(f"Input {key!r} was rejected by the store: {exc}") from exc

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
            raise PermanentStageError(f"No repository location is known for job {job_id!r}")

        return Path(location)
