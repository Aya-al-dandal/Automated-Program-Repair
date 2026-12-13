"""S3 - Static Analysis and Initial Evidence.

The stage runs static analysers over the checkout described by S1, adds
the failure report of the job when one is available, labels every finding
with the enclosing symbol found by S2, and publishes one artefact, the
initial evidence. Repository code is never imported or executed.

Input
-----
* StageContext.inputs["S1.repository_manifest.json"]
* StageContext.inputs["S2.repository_structure.json"]
* Optionally the failure report (for example a traceback) of the job. The
  shared contracts do not define yet which input a job carries, so it
  reaches the stage through failure_report_locator(job_id).

Output
------
One artefact named "initial_evidence.json" (application/json). A stage that
depends on S3 receives it under "S3.initial_evidence.json" and reads it
with decode_evidence().

Analysers
---------
By default the built-in standard-library analyser and Ruff. A tool that is
not installed, crashes or times out does not fail the stage; the evidence
records it under "tools" with status "unavailable" or "failed".
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence

from apr.contracts.artefact_store import ArtefactStore
from apr.contracts.errors import (
    PermanentStageError,
    StageError,
    TransientStageError,
)
from apr.contracts.ids import JobId
from apr.contracts.stages import StageContext, StageResult
from apr.repository.evidence import (
    SEVERITIES,
    Diagnostic,
    InitialEvidence,
    ToolRun,
    build_initial_evidence,
)
from apr.repository.static_analysis import (
    AnalysisResult,
    StaticAnalyzer,
    default_analyzers,
)
from apr.stages.s1_repository_preparation import MANIFEST_NAME, decode_manifest
from apr.stages.s2_repository_structure import STRUCTURE_NAME, decode_structure

MANIFEST_INPUT_KEY = f"S1.{MANIFEST_NAME}"
STRUCTURE_INPUT_KEY = f"S2.{STRUCTURE_NAME}"
EVIDENCE_NAME = "initial_evidence.json"
EVIDENCE_MEDIA_TYPE = "application/json"
EVIDENCE_SCHEMA_VERSION = 1
MAX_FAILURE_REPORT_CHARS = 1_000_000

FailureReportLocator = Callable[[JobId], "str | None"]


def encode_evidence(evidence: InitialEvidence) -> bytes:
    """Return the artefact bytes for the initial evidence."""
    if not isinstance(evidence, InitialEvidence):
        raise TypeError("evidence must be an InitialEvidence")

    by_severity = {severity: 0 for severity in SEVERITIES}

    for diagnostic in evidence.diagnostics:
        by_severity[diagnostic.severity] = by_severity.get(diagnostic.severity, 0) + 1

    document = {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        **evidence.to_dict(),
        "diagnostic_count": len(evidence.diagnostics),
        "diagnostics_by_severity": by_severity,
        "traceback_frame_count": len(evidence.traceback_frames),
    }

    return json.dumps(document, sort_keys=True, indent=2).encode("utf-8")


def decode_evidence(content: bytes) -> InitialEvidence:
    """Rebuild the initial evidence from artefact bytes.

    Raises PermanentStageError when the content is not a valid evidence
    document, because reading the same bytes again cannot help.
    """
    if not isinstance(content, (bytes, bytearray)):
        raise TypeError("content must be bytes")

    try:
        document = json.loads(bytes(content).decode("utf-8"))
    except ValueError as exc:
        raise PermanentStageError(
            f"Initial evidence is not valid JSON: {exc}"
        ) from exc

    if not isinstance(document, dict):
        raise PermanentStageError("Initial evidence must be a JSON object")

    version = document.get("schema_version")

    if version != EVIDENCE_SCHEMA_VERSION:
        raise PermanentStageError(
            f"Unsupported initial evidence schema version: {version!r}"
        )

    try:
        return InitialEvidence.from_dict(document)
    except (KeyError, TypeError, ValueError) as exc:
        raise PermanentStageError(
            f"Initial evidence is malformed: {exc!r}"
        ) from exc


def _read_input(store: ArtefactStore, context: StageContext, key: str) -> bytes:
    reference = context.inputs.get(key)

    if reference is None:
        raise PermanentStageError(f"Required input {key!r} is missing")

    try:
        return store.read(reference)
    except FileNotFoundError as exc:
        raise PermanentStageError(
            f"Input {key!r} does not exist in the store"
        ) from exc
    except OSError as exc:
        raise TransientStageError(f"Could not read input {key!r}: {exc}") from exc
    except ValueError as exc:
        raise PermanentStageError(
            f"Input {key!r} was rejected by the store: {exc}"
        ) from exc


class StaticEvidenceStage:
    """Pipeline stage S3."""

    def __init__(
        self,
        *,
        artefact_store: ArtefactStore,
        analyzers: Sequence[StaticAnalyzer] | None = None,
        failure_report_locator: FailureReportLocator | None = None,
    ) -> None:
        if not isinstance(artefact_store, ArtefactStore):
            raise TypeError("artefact_store must implement ArtefactStore")

        if analyzers is None:
            analyzers = default_analyzers()
        elif isinstance(analyzers, (str, bytes)) or not isinstance(analyzers, Sequence):
            raise TypeError("analyzers must be a sequence of StaticAnalyzer objects")

        if not all(isinstance(item, StaticAnalyzer) for item in analyzers):
            raise TypeError("analyzers must be a sequence of StaticAnalyzer objects")

        if failure_report_locator is not None and not callable(failure_report_locator):
            raise TypeError("failure_report_locator must be callable or None")

        self._artefact_store = artefact_store
        self._analyzers = tuple(analyzers)
        self._failure_report_locator = failure_report_locator

    def run(self, context: StageContext) -> StageResult:
        """Collect static-analysis and failure-report evidence for the job."""
        if not isinstance(context, StageContext):
            raise TypeError("context must be a StageContext")

        store = self._artefact_store
        inspection = decode_manifest(_read_input(store, context, MANIFEST_INPUT_KEY))
        structure = decode_structure(_read_input(store, context, STRUCTURE_INPUT_KEY))

        if (structure.root, structure.head_commit) != (
            inspection.root, inspection.head_commit,
        ):
            raise PermanentStageError(
                "The S1 manifest and the S2 structure describe different checkouts"
            )

        report = self._failure_report(context.job_id)
        diagnostics: list[Diagnostic] = []
        tools: list[ToolRun] = []

        for analyzer in self._analyzers:
            result = analyzer.analyze(inspection)

            if not isinstance(result, AnalysisResult):
                raise PermanentStageError(
                    f"Analyser {type(analyzer).__name__} returned an invalid result"
                )

            tools.append(result.tool)
            diagnostics.extend(result.diagnostics)

        evidence = build_initial_evidence(
            inspection,
            traceback=report,
            structure=structure,
            diagnostics=diagnostics,
            tools=tools,
        )

        try:
            output = store.write(
                job_id=context.job_id,
                stage_id=context.stage_id,
                name=EVIDENCE_NAME,
                iteration=context.iteration,
                content=encode_evidence(evidence),
                media_type=EVIDENCE_MEDIA_TYPE,
            )
        except OSError as exc:
            raise TransientStageError(
                f"Could not store the initial evidence: {exc}"
            ) from exc

        return StageResult(outputs=(output,))

    def _failure_report(self, job_id: JobId) -> str | None:
        if self._failure_report_locator is None:
            return None

        try:
            report = self._failure_report_locator(job_id)
        except StageError:
            raise
        except Exception as exc:
            raise PermanentStageError(
                f"Could not load the failure report of job {job_id!r}: {exc}"
            ) from exc

        if report is None:
            return None

        if not isinstance(report, str):
            raise PermanentStageError(
                f"The failure report of job {job_id!r} must be text"
            )

        return report[:MAX_FAILURE_REPORT_CHARS]
