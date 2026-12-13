"""S2 - Repository Structure Analysis.

The stage reads the repository manifest published by S1, parses the Python
files it lists (without importing or executing them) and publishes one
artefact, the repository structure: modules, symbols, imports and calls.

Input
-----
StageContext.inputs["S1.repository_manifest.json"], the manifest of S1.

Output
------
One artefact named "repository_structure.json" (application/json). A stage
that depends on S2 receives it under "S2.repository_structure.json" and
reads it with decode_structure().

The output is deterministic for a given checkout, so running the stage
again for the same job is safe.
"""

from __future__ import annotations

import json

from apr.contracts.artefact_store import ArtefactStore
from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.contracts.stages import StageContext, StageResult
from apr.repository.structure import (
    RepositoryStructure,
    analyze_repository_structure,
)
from apr.stages.s1_repository_preparation import MANIFEST_NAME, decode_manifest

MANIFEST_INPUT_KEY = f"S1.{MANIFEST_NAME}"
STRUCTURE_NAME = "repository_structure.json"
STRUCTURE_MEDIA_TYPE = "application/json"
STRUCTURE_SCHEMA_VERSION = 1


def encode_structure(structure: RepositoryStructure) -> bytes:
    """Return the artefact bytes for a repository structure."""
    if not isinstance(structure, RepositoryStructure):
        raise TypeError("structure must be a RepositoryStructure")

    document = {
        "schema_version": STRUCTURE_SCHEMA_VERSION,
        **structure.to_dict(),
        "module_count": len(structure.modules),
        "symbol_count": len(structure.symbols),
        "import_count": len(structure.imports),
        "call_count": len(structure.calls),
        "parse_failure_count": len(structure.parse_failures),
    }

    return json.dumps(document, sort_keys=True, indent=2).encode("utf-8")


def decode_structure(content: bytes) -> RepositoryStructure:
    """Rebuild the repository structure from artefact bytes.

    Raises PermanentStageError when the content is not a valid structure
    document, because reading the same bytes again cannot help.
    """
    if not isinstance(content, (bytes, bytearray)):
        raise TypeError("content must be bytes")

    try:
        document = json.loads(bytes(content).decode("utf-8"))
    except ValueError as exc:
        raise PermanentStageError(
            f"Repository structure is not valid JSON: {exc}"
        ) from exc

    if not isinstance(document, dict):
        raise PermanentStageError("Repository structure must be a JSON object")

    version = document.get("schema_version")

    if version != STRUCTURE_SCHEMA_VERSION:
        raise PermanentStageError(
            f"Unsupported repository structure schema version: {version!r}"
        )

    try:
        return RepositoryStructure.from_dict(document)
    except (KeyError, TypeError, ValueError) as exc:
        raise PermanentStageError(
            f"Repository structure is malformed: {exc!r}"
        ) from exc


class RepositoryStructureStage:
    """Pipeline stage S2."""

    def __init__(self, *, artefact_store: ArtefactStore) -> None:
        if not isinstance(artefact_store, ArtefactStore):
            raise TypeError("artefact_store must implement ArtefactStore")

        self._artefact_store = artefact_store

    def run(self, context: StageContext) -> StageResult:
        """Analyse the checkout described by the S1 manifest."""
        if not isinstance(context, StageContext):
            raise TypeError("context must be a StageContext")

        manifest_ref = context.inputs.get(MANIFEST_INPUT_KEY)

        if manifest_ref is None:
            raise PermanentStageError(
                f"Required input {MANIFEST_INPUT_KEY!r} is missing"
            )

        try:
            manifest = self._artefact_store.read(manifest_ref)
        except FileNotFoundError as exc:
            raise PermanentStageError(
                f"Input {MANIFEST_INPUT_KEY!r} does not exist in the store"
            ) from exc
        except OSError as exc:
            raise TransientStageError(
                f"Could not read input {MANIFEST_INPUT_KEY!r}: {exc}"
            ) from exc
        except ValueError as exc:
            raise PermanentStageError(
                f"Input {MANIFEST_INPUT_KEY!r} was rejected by the store: {exc}"
            ) from exc

        structure = analyze_repository_structure(decode_manifest(manifest))

        try:
            output = self._artefact_store.write(
                job_id=context.job_id,
                stage_id=context.stage_id,
                name=STRUCTURE_NAME,
                iteration=context.iteration,
                content=encode_structure(structure),
                media_type=STRUCTURE_MEDIA_TYPE,
            )
        except OSError as exc:
            raise TransientStageError(
                f"Could not store the repository structure: {exc}"
            ) from exc

        return StageResult(outputs=(output,))
