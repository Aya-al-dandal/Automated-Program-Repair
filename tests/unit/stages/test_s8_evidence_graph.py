"""Tests for stage S8 (evidence graph) and for the S1-S8 data flow."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Sequence

import pytest

from apr.contracts.artefacts import ArtefactRef
from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.contracts.stages import Stage, StageContext
from apr.infrastructure.filesystem_artefact_store import FilesystemArtefactStore
from apr.orchestration.default_pipeline import build_default_pipeline_definition
from apr.repository.coverage_evidence import CaseEvidence, CoverageEvidence, LineSpectrum
from apr.repository.evidence import Diagnostic, InitialEvidence, TracebackFrame
from apr.repository.evidence_graph import (
    EDGE_KINDS,
    NODE_KINDS,
    PRIOR_WEIGHTS,
    Edge,
    EvidenceGraph,
    Hint,
    Prior,
    SourceStatus,
    build_evidence_graph,
    path_role,
)
from apr.repository.static_analysis import BuiltinAnalyzer
from apr.repository.structure import (
    CallReference,
    ImportReference,
    ParseFailure,
    RepositoryStructure,
    SymbolDefinition,
)
from apr.stages.s1_repository_preparation import RepositoryPreparationStage, decode_manifest
from apr.stages.s2_repository_structure import (
    STRUCTURE_NAME,
    RepositoryStructureStage,
    encode_structure,
)
from apr.stages.s3_static_evidence import EVIDENCE_NAME, StaticEvidenceStage, encode_evidence
from apr.stages.s4_test_execution import TestExecutionStage
from apr.stages.s5_coverage_evidence import (
    COVERAGE_EVIDENCE_NAME,
    CoverageEvidenceStage,
    encode_coverage_evidence,
)
from apr.stages.s8_evidence_graph import (
    COVERAGE_INPUT_KEY,
    EVIDENCE_INPUT_KEY,
    GRAPH_MEDIA_TYPE,
    GRAPH_NAME,
    GRAPH_SCHEMA_VERSION,
    REQUIRED_INPUT_KEYS,
    STRUCTURE_INPUT_KEY,
    EvidenceGraphStage,
    decode_graph,
    encode_graph,
)

HEAD = "e" * 40
JOB = "job-1"
DIV = "symbol:calc.py::div"
ADD = "symbol:calc.py::add"
TEST_DIV = "test:test_calc::test_div"
S6_KEY = "S6.defect_description.json"
CALC = "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    return a / b\n"
TEST_CALC = (
    "from calc import add, div\n"
    "\n"
    "\n"
    "def test_add():\n"
    "    assert add(1, 2) == 3\n"
    "\n"
    "\n"
    "def test_div():\n"
    "    assert div(1, 0) == 0\n"
)


class FakeGit:
    def __init__(self, paths: str) -> None:
        self.paths = paths

    def __call__(
        self, arguments: Sequence[str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        outputs = {
            ("rev-parse", "--show-toplevel"): str(cwd),
            ("rev-parse", "--verify", "HEAD"): HEAD,
            ("status", "--porcelain=v1", "--untracked-files=all"): "",
            ("ls-files", "--cached", "--others", "--exclude-standard", "-z"): self.paths,
        }
        if command not in outputs:
            raise AssertionError(f"Unexpected git command: {command}")
        return subprocess.CompletedProcess(command, 0, outputs[command], "")


class MemoryArtefactStore:
    """In-memory ArtefactStore used only by these tests."""

    def __init__(self) -> None:
        self.items: dict[str, bytes] = {}
        self.reads: list[str] = []
        self.write_error: Exception | None = None
        self.read_error: Exception | None = None

    def write(self, *, job_id, stage_id, name, iteration, content, media_type):
        if self.write_error is not None:
            raise self.write_error
        ref = ArtefactRef(
            job_id=job_id,
            stage_id=stage_id,
            name=name,
            iteration=iteration,
            uri=f"memory://{job_id}/{stage_id}/{iteration}/{name}",
            media_type=media_type,
        )
        self.items[ref.uri] = content
        return ref

    def read(self, ref: ArtefactRef) -> bytes:
        self.reads.append(f"{ref.stage_id}.{ref.name}")
        if self.read_error is not None:
            raise self.read_error
        if ref.uri not in self.items:
            raise FileNotFoundError(ref.uri)
        return self.items[ref.uri]


def make_structure(**changes) -> RepositoryStructure:
    values = dict(
        root="/repo",
        head_commit=HEAD,
        modules=("calc.py", "pkg/__init__.py", "pkg/shapes.py", "test_calc.py"),
        symbols=(
            SymbolDefinition("calc.py", "add", "function", 1, 2),
            SymbolDefinition("calc.py", "div", "function", 5, 6),
            SymbolDefinition("calc.py", "ratio", "function", 9, 10),
            SymbolDefinition("pkg/shapes.py", "Shape", "class", 1, 8),
            SymbolDefinition("pkg/shapes.py", "Shape.area", "function", 2, 3),
            SymbolDefinition("pkg/shapes.py", "Shape.double", "function", 5, 8),
            SymbolDefinition("test_calc.py", "test_add", "function", 4, 5),
            SymbolDefinition("test_calc.py", "test_div", "function", 8, 9),
        ),
        imports=(
            ImportReference("test_calc.py", 1, "calc", "add", None),
            ImportReference("test_calc.py", 1, "calc", "div", None),
            ImportReference("test_calc.py", 2, "pkg", "shapes", None),
            ImportReference("pkg/shapes.py", 1, "calc", None, "c"),
            ImportReference("calc.py", 1, "math", None, None),
        ),
        calls=(
            CallReference("calc.py", 10, "ratio", "div"),
            CallReference("calc.py", 12, "<module>", "print"),
            CallReference("calc.py", 13, "<module>", "add"),
            CallReference("test_calc.py", 5, "test_add", "add"),
            CallReference("test_calc.py", 9, "test_div", "div"),
            CallReference("test_calc.py", 9, "test_div", "shapes.Shape"),
            CallReference("pkg/shapes.py", 6, "Shape.double", "self.area"),
            CallReference("pkg/shapes.py", 7, "Shape.double", "c.add"),
        ),
        parse_failures=(),
    )
    values.update(changes)
    return RepositoryStructure(**values)


def make_static(**changes) -> InitialEvidence:
    values = dict(
        repository_head=HEAD,
        diagnostics=(
            Diagnostic("builtin", "bare-except", "Bare except", "calc.py", 6, 1, "warning", "builtin", "div"),
            Diagnostic("ruff", "E999", "Broken", "calc.py", 20, 1, "error", "ruff", None),
        ),
        traceback_frames=(
            TracebackFrame("test_calc.py", 9, "test_div", None, "test_div"),
            TracebackFrame("calc.py", 6, "div", None, "div"),
        ),
        exception="ZeroDivisionError: division by zero",
        tools=(),
    )
    values.update(changes)
    return InitialEvidence(**values)


def make_coverage(**changes) -> CoverageEvidence:
    values = dict(
        repository_head=HEAD,
        suite_status="failed",
        coverage_available=True,
        tests=(
            CaseEvidence(
                "test_calc", "test_add", "passed", "test_calc.py::test_add", None, (),
                (("calc.py", (2,)), ("test_calc.py", (5,))),
            ),
            CaseEvidence(
                "test_calc", "test_div", "failed", "test_calc.py::test_div", "ZeroDivisionError",
                (("test_calc.py", 9), ("calc.py", 6)),
                (("calc.py", (6,)), ("test_calc.py", (9,))),
            ),
            CaseEvidence("test_calc", "test_skip", "skipped"),
        ),
        spectrum=(LineSpectrum("calc.py", 6, 1, 0), LineSpectrum("test_calc.py", 9, 1, 0)),
    )
    values.update(changes)
    return CoverageEvidence(**values)


def empty_inputs() -> tuple[RepositoryStructure, InitialEvidence, CoverageEvidence]:
    return (
        RepositoryStructure("/repo", HEAD, (), (), (), (), ()),
        InitialEvidence(HEAD, (), (), None, ()),
        CoverageEvidence(HEAD, "no_tests", False, (), ()),
    )


def sample_graph(**options) -> EvidenceGraph:
    return build_evidence_graph(make_structure(), make_static(), make_coverage(), **options)


def edge(graph: EvidenceGraph, source: str, target: str, kind: str) -> Edge:
    (found,) = [
        item for item in graph.edges if (item.source, item.target, item.kind) == (source, target, kind)
    ]
    return found


def targets(graph: EvidenceGraph, source: str, kind: str) -> set[str]:
    return {item.target for item in graph.edges_from(source, kind)}


def stage_context(store, *, parts=None, extra=(), omit=()) -> StageContext:
    """Store the S2, S3 and S5 artefacts and return the S8 context for them."""
    structure, static, coverage = parts or (make_structure(), make_static(), make_coverage())
    documents = [
        ("S2", STRUCTURE_NAME, encode_structure(structure)),
        ("S3", EVIDENCE_NAME, encode_evidence(static)),
        ("S5", COVERAGE_EVIDENCE_NAME, encode_coverage_evidence(coverage)),
        *extra,
    ]
    inputs = {}
    for stage_id, name, content in documents:
        inputs[f"{stage_id}.{name}"] = store.write(
            job_id=JOB, stage_id=stage_id, name=name, iteration=0,
            content=content, media_type="application/json",
        )
    for key in omit:
        del inputs[key]
    return StageContext(job_id=JOB, stage_id="S8", iteration=0, inputs=inputs)


def run_stage(store, context, **options) -> EvidenceGraph:
    (output,) = EvidenceGraphStage(artefact_store=store, **options).run(context).outputs
    return decode_graph(store.read(output))


# --- graph construction ---------------------------------------------------


def test_graph_holds_one_node_per_piece_of_evidence() -> None:
    graph = sample_graph()

    assert graph.repository_head == HEAD
    assert graph.counts()["nodes"] == {
        "file": 4, "symbol": 8, "test": 3, "diagnostic": 2, "exception": 1, "hint": 0,
    }
    assert graph.counts()["edges"] == {
        "contains": 8, "imports": 3, "calls": 7, "covers": 4,
        "fails_at": 2, "reports": 2, "raised_in": 2, "points_to": 0,
    }
    assert set(graph.counts()["nodes"]) == set(NODE_KINDS)
    assert set(graph.counts()["edges"]) == set(EDGE_KINDS)
    assert [node.id for node in graph.nodes] == sorted(node.id for node in graph.nodes)


def test_symbols_are_contained_in_their_file_or_class() -> None:
    graph = sample_graph()
    div = graph.node(DIV)

    assert div is not None
    assert (div.kind, div.path, div.line_start, div.line_end, div.status, div.detail) == (
        "symbol", "calc.py", 5, 6, "source", "function",
    )
    assert targets(graph, "file:calc.py", "contains") == {ADD, DIV, "symbol:calc.py::ratio"}
    assert targets(graph, "file:pkg/shapes.py", "contains") == {"symbol:pkg/shapes.py::Shape"}
    assert targets(graph, "symbol:pkg/shapes.py::Shape", "contains") == {
        "symbol:pkg/shapes.py::Shape.area", "symbol:pkg/shapes.py::Shape.double",
    }
    assert graph.node("file:test_calc.py").status == "test"
    assert graph.node("symbol:test_calc.py::test_div").status == "test"
    assert graph.node("missing") is None


def test_imports_between_repository_files_become_edges() -> None:
    graph = sample_graph()

    assert targets(graph, "file:test_calc.py", "imports") == {"file:calc.py", "file:pkg/shapes.py"}
    assert targets(graph, "file:pkg/shapes.py", "imports") == {"file:calc.py"}
    assert edge(graph, "file:test_calc.py", "file:calc.py", "imports").lines == (1,)
    # The standard library is not part of the repository.
    assert graph.external_imports == 1


def test_calls_are_resolved_to_repository_symbols() -> None:
    graph = sample_graph()

    assert targets(graph, "symbol:calc.py::ratio", "calls") == {DIV}
    assert targets(graph, "file:calc.py", "calls") == {ADD}
    assert targets(graph, "symbol:test_calc.py::test_add", "calls") == {ADD}
    assert targets(graph, "symbol:test_calc.py::test_div", "calls") == {
        DIV, "symbol:pkg/shapes.py::Shape",
    }
    assert targets(graph, "symbol:pkg/shapes.py::Shape.double", "calls") == {
        "symbol:pkg/shapes.py::Shape.area", ADD,
    }
    assert edge(graph, "symbol:calc.py::ratio", DIV, "calls").lines == (10,)
    # print is a builtin, so it has no node.
    assert graph.unresolved_calls == 1


def test_tests_are_linked_to_the_code_they_run_and_fail_in() -> None:
    graph = sample_graph()
    failing = graph.node(TEST_DIV)

    assert (failing.kind, failing.label, failing.status, failing.detail) == (
        "test", "test_div", "failed", "ZeroDivisionError",
    )
    assert graph.node("test:test_calc::test_skip").status == "skipped"
    covers = edge(graph, TEST_DIV, DIV, "covers")
    assert (covers.lines, covers.weight) == ((6,), 1.0)
    assert targets(graph, "test:test_calc::test_add", "covers") == {
        ADD, "symbol:test_calc.py::test_add",
    }
    assert targets(graph, "test:test_calc::test_skip", "covers") == set()
    # The last location of the failure report is where it was raised.
    assert edge(graph, TEST_DIV, DIV, "fails_at").weight == 1.0
    assert edge(graph, TEST_DIV, "symbol:test_calc.py::test_div", "fails_at").weight == 0.5
    assert {item.source for item in graph.edges_to(DIV, "covers")} == {TEST_DIV}


def test_static_findings_and_the_traceback_point_at_code() -> None:
    graph = sample_graph()
    finding = graph.node("diagnostic:0")

    assert (finding.label, finding.status, finding.detail, finding.line_start) == (
        "builtin:bare-except", "warning", "Bare except", 6,
    )
    assert edge(graph, "diagnostic:0", DIV, "reports").weight == 0.5
    # Line 20 lies in no symbol, so the finding is attached to the file.
    assert edge(graph, "diagnostic:1", "file:calc.py", "reports").weight == 1.0
    assert graph.node("exception:traceback").label == "ZeroDivisionError: division by zero"
    assert edge(graph, "exception:traceback", DIV, "raised_in").weight == 1.0
    assert (
        edge(graph, "exception:traceback", "symbol:test_calc.py::test_div", "raised_in").weight
        == 0.5
    )


def test_priors_combine_the_evidence_for_code_under_test() -> None:
    graph = sample_graph()

    assert abs(sum(weight for _, weight in PRIOR_WEIGHTS) - 1.0) < 1e-9
    assert graph.priors == (
        Prior(
            DIV, 0.85,
            (("coverage", 1.0), ("failure", 1.0), ("traceback", 1.0), ("static", 0.5)),
        ),
        Prior("file:calc.py", 0.1, (("static", 1.0),)),
    )
    # Test code shows where the defect surfaces and gets no prior.
    assert all(graph.node(prior.node).status == "source" for prior in graph.priors)


def test_lines_shared_with_passing_tests_are_less_suspicious() -> None:
    covered = (("calc.py", (6,)),)
    tests = (
        CaseEvidence("t", "bad", "error", "t.py::bad", None, (), covered),
        *(CaseEvidence("t", f"ok{n}", "passed", f"t.py::ok{n}", None, (), covered) for n in range(3)),
    )
    coverage = make_coverage(tests=tests, spectrum=(LineSpectrum("calc.py", 6, 1, 3),))

    graph = build_evidence_graph(make_structure(), make_static(diagnostics=(), traceback_frames=(), exception=None), coverage)

    # Ochiai: 1 / sqrt(1 failing test * 4 tests on the line) = 0.5
    assert graph.priors == (Prior(DIV, 0.2, (("coverage", 0.5),)),)
    assert graph.node("exception:traceback") is None


def test_evidence_is_attached_to_the_innermost_symbol() -> None:
    static = make_static(
        diagnostics=(Diagnostic("ruff", "F841", "Unused", "pkg/shapes.py", 2, 1, "warning", "ruff", None),),
        traceback_frames=(),
        exception=None,
    )

    graph = build_evidence_graph(make_structure(), static, make_coverage())

    assert targets(graph, "diagnostic:0", "reports") == {"symbol:pkg/shapes.py::Shape.area"}


def test_a_name_defined_twice_gets_two_nodes() -> None:
    structure = make_structure(
        modules=("a.py",),
        symbols=(
            SymbolDefinition("a.py", "f", "function", 5, 6),
            SymbolDefinition("a.py", "f", "function", 1, 2),
        ),
        imports=(),
        calls=(CallReference("a.py", 8, "<module>", "f"),),
    )
    static = make_static(
        diagnostics=(Diagnostic("ruff", "X", "m", "a.py", 6, 1, "error", "ruff", None),),
        traceback_frames=(),
        exception=None,
    )

    graph = build_evidence_graph(structure, static, empty_inputs()[2])

    assert targets(graph, "file:a.py", "contains") == {"symbol:a.py::f", "symbol:a.py::f@5"}
    assert targets(graph, "diagnostic:0", "reports") == {"symbol:a.py::f@5"}
    assert targets(graph, "file:a.py", "calls") == {"symbol:a.py::f"}


def test_syntax_errors_found_by_s2_are_part_of_the_graph() -> None:
    structure = make_structure(parse_failures=(ParseFailure("pkg/__init__.py", 3, 1, "invalid syntax"),))

    graph = build_evidence_graph(structure, make_static(), make_coverage())

    node = graph.node("diagnostic:parse:0")
    assert (node.label, node.status, node.detail) == ("parser:syntax-error", "error", "invalid syntax")
    assert edge(graph, "diagnostic:parse:0", "file:pkg/__init__.py", "reports").lines == (3,)
    assert Prior("file:pkg/__init__.py", 0.1, (("static", 1.0),)) in graph.priors


@pytest.mark.parametrize(
    ("path", "role"),
    [
        ("calc.py", "source"),
        ("src/pkg/mod.py", "source"),
        ("contest.py", "source"),
        ("testing/tools.py", "source"),
        ("test_calc.py", "test"),
        ("pkg/calc_test.py", "test"),
        ("conftest.py", "test"),
        ("tests/helpers.py", "test"),
        ("pkg/test/data.py", "test"),
    ],
)
def test_path_role(path: str, role: str) -> None:
    assert path_role(path) == role


# --- missing evidence -----------------------------------------------------


def test_no_evidence_gives_an_empty_graph() -> None:
    graph = build_evidence_graph(*empty_inputs())

    assert (graph.nodes, graph.edges, graph.priors) == ((), (), ())
    assert (graph.unresolved_calls, graph.external_imports) == (0, 0)
    assert decode_graph(encode_graph(graph)) == graph


def test_structure_alone_gives_a_graph_without_priors() -> None:
    _, static, coverage = empty_inputs()

    graph = build_evidence_graph(make_structure(), static, coverage)

    assert graph.counts()["nodes"]["symbol"] == 8
    assert graph.counts()["edges"]["calls"] == 7
    assert graph.priors == ()


def test_priors_do_not_need_coverage() -> None:
    tests = (CaseEvidence("test_calc", "test_div", "failed", None, "boom", (("calc.py", 6),), ()),)
    coverage = make_coverage(coverage_available=False, tests=tests, spectrum=())

    graph = build_evidence_graph(make_structure(), make_static(), coverage)

    assert graph.counts()["edges"]["covers"] == 0
    assert graph.priors[0] == Prior(
        DIV, 0.45, (("failure", 1.0), ("traceback", 1.0), ("static", 0.5))
    )


def test_a_spectrum_without_a_covered_failing_test_is_ignored() -> None:
    tests = (CaseEvidence("t", "ok", "passed", "t.py::ok", None, (), (("calc.py", (6,)),)),)
    coverage = make_coverage(tests=tests, spectrum=(LineSpectrum("calc.py", 6, 1, 1),))
    _, static, _ = empty_inputs()

    graph = build_evidence_graph(make_structure(), static, coverage)

    assert graph.priors == ()


def test_evidence_about_an_unlisted_file_still_gets_a_node() -> None:
    static = make_static(
        diagnostics=(),
        traceback_frames=(TracebackFrame("other/tool.py", 3, "run", None, None),),
        exception=None,
    )

    graph = build_evidence_graph(make_structure(), static, make_coverage())

    assert graph.node("file:other/tool.py").status == "source"
    assert graph.node("exception:traceback").label == "traceback"
    assert targets(graph, "exception:traceback", "raised_in") == {"file:other/tool.py"}
    known = {node.id for node in graph.nodes}
    assert all(item.source in known and item.target in known for item in graph.edges)


def test_an_exception_without_frames_is_kept() -> None:
    static = make_static(diagnostics=(), traceback_frames=(), exception="KeyError: 'x'")

    graph = build_evidence_graph(make_structure(), static, make_coverage())

    assert graph.node("exception:traceback").label == "KeyError: 'x'"
    assert graph.edges_from("exception:traceback") == ()


def test_inputs_for_different_commits_are_rejected() -> None:
    with pytest.raises(ValueError, match="different commits"):
        build_evidence_graph(make_structure(), make_static(repository_head="f" * 40), make_coverage())


@pytest.mark.parametrize("position", [0, 1, 2])
def test_inputs_of_the_wrong_type_are_rejected(position: int) -> None:
    arguments = [make_structure(), make_static(), make_coverage()]
    arguments[position] = {}

    with pytest.raises(TypeError):
        build_evidence_graph(*arguments)


def test_the_graph_does_not_depend_on_the_order_of_the_evidence() -> None:
    structure = make_structure()
    shuffled = make_structure(
        modules=tuple(reversed(structure.modules)),
        symbols=tuple(reversed(structure.symbols)),
        imports=tuple(reversed(structure.imports)),
        calls=tuple(reversed(structure.calls)),
    )

    first = build_evidence_graph(structure, make_static(), make_coverage())
    second = build_evidence_graph(shuffled, make_static(), make_coverage())

    assert encode_graph(first) == encode_graph(second)


# --- hints ----------------------------------------------------------------


def test_hints_point_at_a_symbol_a_line_or_a_file() -> None:
    hints = {
        S6_KEY: [
            Hint("calc.py", symbol="ratio", detail="named in the report", weight=0.5),
            Hint("calc.py", line=2),
            Hint("pkg/shapes.py"),
            Hint("calc.py", line=6, symbol="unknown"),
        ]
    }

    graph = sample_graph(hints=hints)

    first = graph.node(f"hint:{S6_KEY}:0")
    assert (first.kind, first.label, first.detail) == ("hint", S6_KEY, "named in the report")
    assert edge(graph, first.id, "symbol:calc.py::ratio", "points_to").weight == 0.5
    assert targets(graph, f"hint:{S6_KEY}:1", "points_to") == {ADD}
    assert targets(graph, f"hint:{S6_KEY}:2", "points_to") == {"file:pkg/shapes.py"}
    # An unknown symbol name falls back to the line.
    assert targets(graph, f"hint:{S6_KEY}:3", "points_to") == {DIV}
    scores = {prior.node: prior for prior in graph.priors}
    assert scores["symbol:calc.py::ratio"] == Prior("symbol:calc.py::ratio", 0.05, (("hint", 0.5),))
    assert scores[ADD] == Prior(ADD, 0.1, (("hint", 1.0),))
    assert scores[DIV].score == 0.95


@pytest.mark.parametrize(
    "arguments",
    [
        {"path": ""},
        {"path": "/etc/passwd"},
        {"path": "../other.py"},
        {"path": "a\\b.py"},
        {"path": "a.py", "line": -1},
        {"path": "a.py", "line": True},
        {"path": "a.py", "symbol": ""},
        {"path": "a.py", "detail": None},
        {"path": "a.py", "weight": 1.5},
        {"path": "a.py", "weight": -0.1},
        {"path": "a.py", "weight": float("nan")},
    ],
)
def test_invalid_hints_are_rejected(arguments: dict) -> None:
    with pytest.raises(ValueError):
        Hint(**arguments)


def test_hints_must_be_hint_objects() -> None:
    with pytest.raises(TypeError):
        sample_graph(hints={S6_KEY: [{"path": "calc.py"}]})


# --- artefact -------------------------------------------------------------


def test_graph_survives_encoding() -> None:
    graph = sample_graph(sources=[SourceStatus(STRUCTURE_INPUT_KEY, "used")])
    content = encode_graph(graph)
    document = json.loads(content)

    assert decode_graph(content) == graph
    assert document["schema_version"] == GRAPH_SCHEMA_VERSION
    assert document["counts"] == graph.counts()
    assert document["sources"] == [{"key": STRUCTURE_INPUT_KEY, "status": "used", "detail": ""}]
    assert document["priors"][0]["signals"]["coverage"] == 1.0
    assert content == encode_graph(graph)


def test_encode_rejects_other_objects() -> None:
    with pytest.raises(TypeError):
        encode_graph({})
    with pytest.raises(TypeError):
        decode_graph("{}")


@pytest.mark.parametrize("content", [b"not json", b"[]", b'{"schema_version": 2}', b"{}"])
def test_decode_rejects_documents_that_are_not_a_graph(content: bytes) -> None:
    with pytest.raises(PermanentStageError):
        decode_graph(content)


def _set(path: tuple, value):
    def change(document: dict) -> None:
        target = document
        for step in path[:-1]:
            target = target[step]
        target[path[-1]] = value

    return change


def _duplicate_node(document: dict) -> None:
    document["nodes"].append(dict(document["nodes"][0]))


def _drop_edges(document: dict) -> None:
    del document["edges"]


@pytest.mark.parametrize(
    "change",
    [
        _set(("nodes", 0, "kind"), "mystery"),
        _set(("nodes", 0, "id"), ""),
        _set(("nodes", 0, "line_start"), True),
        _set(("nodes", 0, "path"), "/etc/passwd"),
        _set(("nodes", 0, "label"), 5),
        _set(("nodes", 0), "node"),
        _set(("nodes",), {}),
        _duplicate_node,
        _drop_edges,
        _set(("edges", 0, "target"), "file:nowhere"),
        _set(("edges", 0, "kind"), "likes"),
        _set(("edges", 0, "weight"), -1),
        _set(("edges", 0, "weight"), "1"),
        _set(("edges", 0, "lines"), ["1"]),
        _set(("edges", 0, "lines"), 3),
        _set(("priors", 0, "node"), "symbol:none"),
        _set(("priors", 0, "score"), 1.5),
        _set(("priors", 0, "signals"), {"magic": 1.0}),
        _set(("sources", 0, "status"), "maybe"),
        _set(("unresolved_calls",), -1),
        _set(("external_imports",), None),
        _set(("repository_head",), ""),
    ],
)
def test_decode_rejects_malformed_graphs(change) -> None:
    graph = sample_graph(sources=[SourceStatus(STRUCTURE_INPUT_KEY, "used")])
    document = json.loads(encode_graph(graph))
    change(document)

    with pytest.raises(PermanentStageError):
        decode_graph(json.dumps(document).encode("utf-8"))


# --- stage ----------------------------------------------------------------


def test_stage_publishes_the_graph() -> None:
    store = MemoryArtefactStore()
    stage = EvidenceGraphStage(artefact_store=store)
    context = stage_context(store)

    result = stage.run(context)

    assert isinstance(stage, Stage)
    (output,) = result.outputs
    assert (output.job_id, output.stage_id, output.name, output.iteration, output.media_type) == (
        JOB, "S8", GRAPH_NAME, 0, GRAPH_MEDIA_TYPE,
    )
    assert result.signal is None
    graph = decode_graph(store.read(output))
    assert graph.sources == tuple(SourceStatus(key, "used") for key in REQUIRED_INPUT_KEYS)
    assert graph.priors[0].node == DIV
    assert graph.nodes == sample_graph().nodes
    assert graph.edges == sample_graph().edges


def test_stage_output_is_the_same_for_the_same_inputs() -> None:
    store = MemoryArtefactStore()
    context = stage_context(store)
    stage = EvidenceGraphStage(artefact_store=store)

    (first,) = stage.run(context).outputs
    content = store.read(first)
    (second,) = stage.run(context).outputs

    assert store.read(second) == content


def test_stage_marks_empty_evidence() -> None:
    store = MemoryArtefactStore()

    graph = run_stage(store, stage_context(store, parts=empty_inputs()))

    assert graph.sources == tuple(SourceStatus(key, "empty") for key in REQUIRED_INPUT_KEYS)
    assert graph.nodes == ()


def test_inputs_without_a_contributor_are_listed_but_not_read() -> None:
    store = MemoryArtefactStore()
    context = stage_context(store, extra=[("S6", "defect_description.json", b"\x00 not for S8")])

    graph = run_stage(store, context)

    assert SourceStatus(S6_KEY, "not_integrated", "No contributor is registered") in graph.sources
    assert S6_KEY not in store.reads
    assert graph.counts()["nodes"]["hint"] == 0


def test_a_contributor_turns_an_optional_input_into_hints() -> None:
    store = MemoryArtefactStore()
    context = stage_context(
        store,
        extra=[
            ("S6", "defect_description.json", b'{"function": "ratio"}'),
            ("S7", "history.json", b"[]"),
        ],
    )
    seen = []

    def from_report(content: bytes):
        seen.append(content)
        yield Hint("calc.py", symbol=json.loads(content)["function"], weight=0.8)

    graph = run_stage(
        store,
        context,
        contributors={
            S6_KEY: from_report,
            "S7.history.json": lambda content: [],
            "S9.unknown.json": lambda content: [Hint("calc.py")],
        },
    )

    assert seen == [b'{"function": "ratio"}']
    assert graph.sources[3:] == (
        SourceStatus(S6_KEY, "used"),
        SourceStatus("S7.history.json", "empty"),
        SourceStatus("S9.unknown.json", "missing", "The input was not provided"),
    )
    assert targets(graph, f"hint:{S6_KEY}:0", "points_to") == {"symbol:calc.py::ratio"}
    assert graph.counts()["nodes"]["hint"] == 1


@pytest.mark.parametrize("error", [ValueError("bad"), KeyError("k"), TypeError("t")])
def test_a_contributor_that_rejects_its_input_fails_the_stage(error: Exception) -> None:
    store = MemoryArtefactStore()
    context = stage_context(store, extra=[("S6", "defect_description.json", b"{}")])

    def broken(content: bytes):
        raise error

    with pytest.raises(PermanentStageError, match="contributor"):
        EvidenceGraphStage(artefact_store=store, contributors={S6_KEY: broken}).run(context)


def test_a_contributor_that_returns_something_else_fails_the_stage() -> None:
    store = MemoryArtefactStore()
    context = stage_context(store, extra=[("S6", "defect_description.json", b"{}")])

    with pytest.raises(PermanentStageError):
        EvidenceGraphStage(
            artefact_store=store, contributors={S6_KEY: lambda content: ["calc.py"]}
        ).run(context)


def test_stage_errors_of_a_contributor_keep_their_class() -> None:
    store = MemoryArtefactStore()
    context = stage_context(store, extra=[("S6", "defect_description.json", b"{}")])

    def busy(content: bytes):
        raise TransientStageError("try again")

    with pytest.raises(TransientStageError, match="try again"):
        EvidenceGraphStage(artefact_store=store, contributors={S6_KEY: busy}).run(context)


@pytest.mark.parametrize("key", REQUIRED_INPUT_KEYS)
def test_a_missing_required_input_fails_the_stage(key: str) -> None:
    store = MemoryArtefactStore()
    context = stage_context(store, omit=[key])

    with pytest.raises(PermanentStageError, match="missing"):
        EvidenceGraphStage(artefact_store=store).run(context)


def test_an_input_that_is_not_in_the_store_fails_the_stage() -> None:
    store = MemoryArtefactStore()
    context = stage_context(store)
    store.items.clear()

    with pytest.raises(PermanentStageError, match="does not exist"):
        EvidenceGraphStage(artefact_store=store).run(context)


@pytest.mark.parametrize(
    ("error", "expected"),
    [(OSError("disk"), TransientStageError), (ValueError("bad ref"), PermanentStageError)],
)
def test_store_read_failures_are_classified(error: Exception, expected: type) -> None:
    store = MemoryArtefactStore()
    context = stage_context(store)
    store.read_error = error

    with pytest.raises(expected):
        EvidenceGraphStage(artefact_store=store).run(context)


def test_a_store_write_failure_is_transient() -> None:
    store = MemoryArtefactStore()
    context = stage_context(store)
    store.write_error = OSError("disk full")

    with pytest.raises(TransientStageError, match="disk full"):
        EvidenceGraphStage(artefact_store=store).run(context)


def test_a_malformed_input_fails_the_stage() -> None:
    store = MemoryArtefactStore()
    context = stage_context(store)
    store.items[context.inputs[COVERAGE_INPUT_KEY].uri] = b"{}"

    with pytest.raises(PermanentStageError):
        EvidenceGraphStage(artefact_store=store).run(context)


def test_inputs_for_different_commits_fail_the_stage() -> None:
    store = MemoryArtefactStore()
    parts = (make_structure(), make_static(), make_coverage(repository_head="f" * 40))
    context = stage_context(store, parts=parts)

    with pytest.raises(PermanentStageError, match="different commits"):
        EvidenceGraphStage(artefact_store=store).run(context)


def test_stage_rejects_invalid_configuration() -> None:
    store = MemoryArtefactStore()

    with pytest.raises(TypeError):
        EvidenceGraphStage(artefact_store=object())
    with pytest.raises(TypeError):
        EvidenceGraphStage(artefact_store=store, contributors={S6_KEY: "not callable"})
    with pytest.raises(TypeError):
        EvidenceGraphStage(artefact_store=store, contributors={"": lambda content: []})
    with pytest.raises(ValueError):
        EvidenceGraphStage(artefact_store=store, contributors={EVIDENCE_INPUT_KEY: lambda content: []})
    with pytest.raises(TypeError):
        EvidenceGraphStage(artefact_store=store).run({})


# --- data flow S1 to S8 ---------------------------------------------------


def test_full_chain_from_s1_to_s8_on_a_repository_with_a_defect(tmp_path: Path) -> None:
    files = {"calc.py": CALC, "test_calc.py": TEST_CALC}
    root = tmp_path / "repo"
    root.mkdir()
    for name, content in files.items():
        (root / name).write_text(content, encoding="utf-8")
    git = FakeGit("".join(f"{name}\0" for name in files))
    store = FilesystemArtefactStore(tmp_path / "artefacts")
    definition = build_default_pipeline_definition()

    def run(stage, stage_id: str, *inputs: ArtefactRef) -> ArtefactRef:
        provided = {f"{ref.stage_id}.{ref.name}": ref for ref in inputs}
        # A stage only receives outputs of the dependencies the pipeline declares.
        assert {ref.stage_id for ref in inputs} <= set(definition.dependencies_for(stage_id))
        context = StageContext(job_id=JOB, stage_id=stage_id, iteration=0, inputs=provided)
        (output,) = stage.run(context).outputs
        return output

    s1 = run(
        RepositoryPreparationStage(
            artefact_store=store, repository_locator=lambda job_id: root, git_runner=git
        ),
        "S1",
    )
    s2 = run(RepositoryStructureStage(artefact_store=store), "S2", s1)
    s3 = run(StaticEvidenceStage(artefact_store=store, analyzers=[BuiltinAnalyzer()]), "S3", s1, s2)
    s4 = run(TestExecutionStage(artefact_store=store, timeout_seconds=60), "S4", s1)
    s5 = run(CoverageEvidenceStage(artefact_store=store), "S5", s4)
    # S6 belongs to another team member; S8 must work whatever it contains.
    s6 = store.write(
        job_id=JOB, stage_id="S6", name="defect_description.json", iteration=0,
        content=b"owned by another stage", media_type="application/json",
    )
    assert {"S2", "S3", "S5"} <= set(definition.dependencies_for("S8"))
    s8 = run(EvidenceGraphStage(artefact_store=store), "S8", s2, s3, s5, s6)

    assert f"{s8.stage_id}.{s8.name}" == "S8.evidence_graph.json"
    graph = decode_graph(store.read(s8))
    manifest = decode_manifest(store.read(s1))

    assert graph.repository_head == manifest.head_commit == HEAD
    assert [(item.key, item.status) for item in graph.sources] == [
        (STRUCTURE_INPUT_KEY, "used"),
        (EVIDENCE_INPUT_KEY, "used" if graph.counts()["nodes"]["diagnostic"] else "empty"),
        (COVERAGE_INPUT_KEY, "used"),
        (S6_KEY, "not_integrated"),
    ]
    # The defective function is the best supported location.
    assert graph.priors[0].node == DIV
    assert dict(graph.priors[0].signals) == {"coverage": 1.0, "failure": 1.0}
    assert graph.priors[0].score == 0.65
    assert ADD not in {prior.node for prior in graph.priors}
    assert {item.source for item in graph.edges_to(DIV, "covers")} == {TEST_DIV}
    assert {item.source for item in graph.edges_to(DIV, "fails_at")} == {TEST_DIV}
    assert {item.source for item in graph.edges_to(DIV, "calls")} == {"symbol:test_calc.py::test_div"}
    assert targets(graph, "file:test_calc.py", "imports") == {"file:calc.py"}
    assert graph.node(TEST_DIV).status == "failed"
    assert graph.node("test:test_calc::test_add").status == "passed"
    # Every path in the graph is a file of the S1 manifest.
    listed = {item.path for item in manifest.files}
    assert {node.path for node in graph.nodes if node.path is not None} <= listed
