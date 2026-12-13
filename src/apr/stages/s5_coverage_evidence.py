"""S5 - Coverage and Execution Evidence Collection.

The stage turns the test execution of S4 into evidence for the later
stages: which lines every test executed, what is known about every
failing test, and how many failing and passing tests executed each line.
Nothing is executed here; S4 already ran the tests under coverage.

Input
-----
* StageContext.inputs["S4.test_execution.json"]

Output
------
One artefact named "coverage_evidence.json" (application/json). A stage
that depends on S5 receives it under "S5.coverage_evidence.json" and reads
it with decode_coverage_evidence().

Results and errors
------------------
A run without tests, without coverage, or stopped at the time limit still
gives a valid (possibly empty) evidence document; "suite_status" and
"coverage_available" say what happened. The stage raises only for a
missing or invalid input and for store failures.
"""

from __future__ import annotations

import json

from apr.contracts.artefact_store import ArtefactStore
from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.contracts.stages import StageContext, StageResult
from apr.repository.coverage_evidence import (
    CoverageEvidence,
    build_coverage_evidence,
)
from apr.stages.s4_test_execution import EXECUTION_NAME, decode_execution

EXECUTION_INPUT_KEY = f"S4.{EXECUTION_NAME}"
COVERAGE_EVIDENCE_NAME = "coverage_evidence.json"
COVERAGE_EVIDENCE_MEDIA_TYPE = "application/json"
COVERAGE_EVIDENCE_SCHEMA_VERSION = 1


def encode_coverage_evidence(evidence: CoverageEvidence) -> bytes:
    """Return the artefact bytes for the coverage evidence."""
    if not isinstance(evidence, CoverageEvidence):
        raise TypeError("evidence must be a CoverageEvidence")

    document = {
        "schema_version": COVERAGE_EVIDENCE_SCHEMA_VERSION,
        **evidence.to_dict(),
        "counts": evidence.counts(),
        "failing_tests": [
            {"classname": item.classname, "name": item.name}
            for item in evidence.failing_tests
        ],
    }

    return json.dumps(document, sort_keys=True, indent=2).encode("utf-8")


def decode_coverage_evidence(content: bytes) -> CoverageEvidence:
    """Rebuild the coverage evidence from artefact bytes.

    Raises PermanentStageError when the content is not a valid document,
    because reading the same bytes again cannot help.
    """
    if not isinstance(content, (bytes, bytearray)):
        raise TypeError("content must be bytes")

    try:
        document = json.loads(bytes(content).decode("utf-8"))
    except ValueError as exc:
        raise PermanentStageError(
            f"Coverage evidence is not valid JSON: {exc}"
        ) from exc

    if not isinstance(document, dict):
        raise PermanentStageError("Coverage evidence must be a JSON object")

    version = document.get("schema_version")

    if version != COVERAGE_EVIDENCE_SCHEMA_VERSION:
        raise PermanentStageError(
            f"Unsupported coverage evidence schema version: {version!r}"
        )

    try:
        return CoverageEvidence.from_dict(document)
    except (KeyError, TypeError, ValueError) as exc:
        raise PermanentStageError(
            f"Coverage evidence is malformed: {exc!r}"
        ) from exc


class CoverageEvidenceStage:
    """Pipeline stage S5."""

    def __init__(self, *, artefact_store: ArtefactStore) -> None:
        if not isinstance(artefact_store, ArtefactStore):
            raise TypeError("artefact_store must implement ArtefactStore")

        self._artefact_store = artefact_store

    def run(self, context: StageContext) -> StageResult:
        """Derive coverage and failing-test evidence for the job."""
        if not isinstance(context, StageContext):
            raise TypeError("context must be a StageContext")

        execution = decode_execution(self._read_execution(context))
        evidence = build_coverage_evidence(execution)

        try:
            reference = self._artefact_store.write(
                job_id=context.job_id,
                stage_id=context.stage_id,
                name=COVERAGE_EVIDENCE_NAME,
                iteration=context.iteration,
                content=encode_coverage_evidence(evidence),
                media_type=COVERAGE_EVIDENCE_MEDIA_TYPE,
            )
        except OSError as exc:
            raise TransientStageError(
                f"Could not store the coverage evidence: {exc}"
            ) from exc

        return StageResult(outputs=(reference,))

    def _read_execution(self, context: StageContext) -> bytes:
        reference = context.inputs.get(EXECUTION_INPUT_KEY)

        if reference is None:
            raise PermanentStageError(
                f"Required input {EXECUTION_INPUT_KEY!r} is missing"
            )

        try:
            return self._artefact_store.read(reference)
        except FileNotFoundError as exc:
            raise PermanentStageError(
                f"Input {EXECUTION_INPUT_KEY!r} does not exist in the store"
            ) from exc
        except OSError as exc:
            raise TransientStageError(
                f"Could not read input {EXECUTION_INPUT_KEY!r}: {exc}"
            ) from exc
        except ValueError as exc:
            raise PermanentStageError(
                f"Input {EXECUTION_INPUT_KEY!r} was rejected by the store: {exc}"
            ) from exc
