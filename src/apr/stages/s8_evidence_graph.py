"""Stage S8: evidence graph construction.

Reads the repository structure (S2), the static evidence (S3) and the
coverage evidence (S5) and publishes one typed evidence graph with a prior
per code location.  Nothing of the inspected repository is read or run.

The pipeline also hands S8 the outputs of S6 (defect description) and S7
(change history).  Their formats are owned by other stages, so S8 does not
parse them itself: a contributor registered for an input key turns that
artefact into hints.  An input without a contributor is listed in the graph
as not integrated and is otherwise ignored.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping

from apr.contracts.artefact_store import ArtefactStore
from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.contracts.stages import StageContext, StageResult
from apr.repository.evidence_graph import (
    EvidenceGraph,
    Hint,
    SourceStatus,
    build_evidence_graph,
)
from apr.stages.s2_repository_structure import STRUCTURE_NAME, decode_structure
from apr.stages.s3_static_evidence import EVIDENCE_NAME, decode_evidence
from apr.stages.s5_coverage_evidence import (
    COVERAGE_EVIDENCE_NAME,
    decode_coverage_evidence,
)

STRUCTURE_INPUT_KEY = f"S2.{STRUCTURE_NAME}"
EVIDENCE_INPUT_KEY = f"S3.{EVIDENCE_NAME}"
COVERAGE_INPUT_KEY = f"S5.{COVERAGE_EVIDENCE_NAME}"
REQUIRED_INPUT_KEYS = (STRUCTURE_INPUT_KEY, EVIDENCE_INPUT_KEY, COVERAGE_INPUT_KEY)
GRAPH_NAME = "evidence_graph.json"
GRAPH_MEDIA_TYPE = "application/json"
GRAPH_SCHEMA_VERSION = 1

# Turns the bytes of one optional input artefact into hints.
Contributor = Callable[[bytes], Iterable[Hint]]


def encode_graph(graph: EvidenceGraph) -> bytes:
    """Return the artefact bytes for the evidence graph."""
    if not isinstance(graph, EvidenceGraph):
        raise TypeError("graph must be an EvidenceGraph")

    document = {
        "schema_version": GRAPH_SCHEMA_VERSION,
        **graph.to_dict(),
        "counts": graph.counts(),
    }

    return json.dumps(document, sort_keys=True, indent=2).encode("utf-8")


def decode_graph(content: bytes) -> EvidenceGraph:
    """Rebuild the evidence graph from artefact bytes.

    Raises PermanentStageError when the content is not a valid document,
    because reading the same bytes again cannot help.
    """
    if not isinstance(content, (bytes, bytearray)):
        raise TypeError("content must be bytes")

    try:
        document = json.loads(bytes(content).decode("utf-8"))
    except ValueError as exc:
        raise PermanentStageError(f"Evidence graph is not valid JSON: {exc}") from exc

    if not isinstance(document, dict):
        raise PermanentStageError("Evidence graph must be a JSON object")

    version = document.get("schema_version")

    if version != GRAPH_SCHEMA_VERSION:
        raise PermanentStageError(f"Unsupported evidence graph schema version: {version!r}")

    try:
        return EvidenceGraph.from_dict(document)
    except (KeyError, TypeError, ValueError) as exc:
        raise PermanentStageError(f"Evidence graph is malformed: {exc!r}") from exc


class EvidenceGraphStage:
    """Pipeline stage S8."""

    def __init__(
        self,
        *,
        artefact_store: ArtefactStore,
        contributors: Mapping[str, Contributor] | None = None,
    ) -> None:
        if not isinstance(artefact_store, ArtefactStore):
            raise TypeError("artefact_store must implement ArtefactStore")

        registered = dict(contributors or {})

        for key, contributor in registered.items():
            if not isinstance(key, str) or not key:
                raise TypeError("contributor keys must be non-empty input keys")
            if not callable(contributor):
                raise TypeError(f"The contributor for {key!r} must be callable")
            if key in REQUIRED_INPUT_KEYS:
                raise ValueError(f"{key!r} is read by the stage itself")

        self._artefact_store = artefact_store
        self._contributors = registered

    def run(self, context: StageContext) -> StageResult:
        """Build and publish the evidence graph for the job."""
        if not isinstance(context, StageContext):
            raise TypeError("context must be a StageContext")

        structure = decode_structure(self._read(context, STRUCTURE_INPUT_KEY))
        static = decode_evidence(self._read(context, EVIDENCE_INPUT_KEY))
        coverage = decode_coverage_evidence(self._read(context, COVERAGE_INPUT_KEY))

        sources = [
            _status(STRUCTURE_INPUT_KEY, bool(structure.modules or structure.symbols)),
            _status(EVIDENCE_INPUT_KEY, bool(static.diagnostics or static.traceback_frames)),
            _status(COVERAGE_INPUT_KEY, bool(coverage.tests)),
        ]
        hints: dict[str, tuple[Hint, ...]] = {}

        for key in sorted((set(context.inputs) | set(self._contributors)) - set(REQUIRED_INPUT_KEYS)):
            contributor = self._contributors.get(key)

            if contributor is None:
                sources.append(
                    SourceStatus(key, "not_integrated", "No contributor is registered")
                )
            elif key not in context.inputs:
                sources.append(SourceStatus(key, "missing", "The input was not provided"))
            else:
                hints[key] = self._contribute(context, key, contributor)
                sources.append(_status(key, bool(hints[key])))

        try:
            graph = build_evidence_graph(
                structure, static, coverage, hints=hints, sources=sources
            )
        except (TypeError, ValueError) as exc:
            raise PermanentStageError(f"Could not build the evidence graph: {exc}") from exc

        try:
            reference = self._artefact_store.write(
                job_id=context.job_id,
                stage_id=context.stage_id,
                name=GRAPH_NAME,
                iteration=context.iteration,
                content=encode_graph(graph),
                media_type=GRAPH_MEDIA_TYPE,
            )
        except OSError as exc:
            raise TransientStageError(f"Could not store the evidence graph: {exc}") from exc

        return StageResult(outputs=(reference,))

    def _contribute(
        self, context: StageContext, key: str, contributor: Contributor
    ) -> tuple[Hint, ...]:
        content = self._read(context, key)

        try:
            return tuple(contributor(content))
        except (PermanentStageError, TransientStageError):
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise PermanentStageError(
                f"The contributor for {key!r} rejected its input: {exc!r}"
            ) from exc

    def _read(self, context: StageContext, key: str) -> bytes:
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


def _status(key: str, has_content: bool) -> SourceStatus:
    return SourceStatus(key, "used" if has_content else "empty")
