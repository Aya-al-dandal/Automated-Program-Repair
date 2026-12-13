"""Tests for stage S5 (coverage and execution evidence) and for the S1-S5 data flow."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Sequence

import pytest

from apr.contracts.artefacts import ArtefactRef
from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.contracts.stages import Cost, Stage, StageContext, StageResult
from apr.infrastructure.filesystem_artefact_store import FilesystemArtefactStore
from apr.orchestration.default_pipeline import build_default_pipeline_definition
from apr.repository.coverage_evidence import (
    CaseEvidence,
    CoverageEvidence,
    LineSpectrum,
    build_coverage_evidence,
    junit_identity,
    parse_failure_locations,
)
from apr.repository.static_analysis import BuiltinAnalyzer
from apr.repository.suite_execution import CaseResult, CoverageRecord, SuiteExecution
from apr.stages.s1_repository_preparation import (
    RepositoryPreparationStage,
    decode_manifest,
)
from apr.stages.s2_repository_structure import (
    RepositoryStructureStage,
    decode_structure,
)
from apr.stages.s3_static_evidence import StaticEvidenceStage, decode_evidence
from apr.stages.s4_test_execution import (
    EXECUTION_MEDIA_TYPE,
    EXECUTION_NAME,
    TestExecutionStage,
    decode_execution,
    encode_execution,
)
from apr.stages.s5_coverage_evidence import (
    COVERAGE_EVIDENCE_MEDIA_TYPE,
    COVERAGE_EVIDENCE_NAME,
    COVERAGE_EVIDENCE_SCHEMA_VERSION,
    EXECUTION_INPUT_KEY,
    CoverageEvidenceStage,
    decode_coverage_evidence,
    encode_coverage_evidence,
)

HEAD = "d" * 40
JOB = "job-1"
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
DETAILS = (
    "    def test_div():\n"
    ">       assert div(1, 0) == 0\n"
    "\n"
    "test_calc.py:9: \n"
    "_ _ _ _ _ _ _ _\n"
    "\n"
    "    def div(a, b):\n"
    ">       return a / b\n"
    "E       ZeroDivisionError: division by zero\n"
    "\n"
    "calc.py:6: ZeroDivisionError\n"
    "/usr/lib/python3/site.py:10: in outside\n"
    "../other.py:3: in outside\n"
    "./pkg/mod.py:4: in inside\n"
    "calc.py:6: ZeroDivisionError\n"
)
LOCATIONS = (("test_calc.py", 9), ("calc.py", 6), ("pkg/mod.py", 4))
MESSAGE = "ZeroDivisionError: division by zero"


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
        self.write_error: Exception | None = None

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
        return self.items[ref.uri]


def make_execution(tests=(), coverage=(), status="failed") -> SuiteExecution:
    return SuiteExecution(
        HEAD, status, 1, False, 1.0, ("pytest",), (), tuple(tests), "", "", tuple(coverage)
    )


def sample_execution() -> SuiteExecution:
    tests = [
        CaseResult("test_calc", "test_skip", "skipped", 0.0, "later"),
        CaseResult("test_calc", "test_div", "failed", 0.1, MESSAGE, DETAILS),
        CaseResult("test_calc", "test_add", "passed", 0.1),
        CaseResult("test_calc", "test_shared", "passed"),
    ]
    coverage = [
        CoverageRecord("test_calc.py::test_add", (("calc.py", (2,)), ("test_calc.py", (5,)))),
        CoverageRecord("test_calc.py::test_div", (("calc.py", (2, 6)), ("test_calc.py", (9,)))),
        CoverageRecord("test_calc.py::test_shared", (("calc.py", (2,)),)),
        CoverageRecord("test_calc.py::test_unknown", (("calc.py", (1,)),)),
    ]
    return make_execution(tests, coverage)


def s5_context(store, execution: SuiteExecution) -> StageContext:
    """Store an S4 artefact and return the S5 context that points to it."""
    ref = store.write(
        job_id=JOB, stage_id="S4", name=EXECUTION_NAME, iteration=0,
        content=encode_execution(execution), media_type=EXECUTION_MEDIA_TYPE,
    )
    return StageContext(
        job_id=JOB, stage_id="S5", iteration=0, inputs={EXECUTION_INPUT_KEY: ref}
    )


# --- helpers ------------------------------------------------------------


@pytest.mark.parametrize(
    ("test_id", "expected"),
    [
        ("test_a.py::test_ok", ("test_a", "test_ok")),
        ("tests/test_a.py::TestX::test_m", ("tests.test_a.TestX", "test_m")),
        ("tests/test_a.py::test_p[a::b-1]", ("tests.test_a", "test_p[a::b-1]")),
        ("pkg/sub/test_a.py::TestX::()::test_m", ("pkg.sub.test_a.TestX", "test_m")),
    ],
)
def test_junit_identity(test_id: str, expected: tuple) -> None:
    assert junit_identity(test_id) == expected


def test_junit_identity_rejects_a_non_string() -> None:
    with pytest.raises(TypeError, match="test_id"):
        junit_identity(5)


def test_failure_locations_keep_only_checkout_paths() -> None:
    assert parse_failure_locations(DETAILS) == LOCATIONS
    assert parse_failure_locations(None) == ()
    assert parse_failure_locations("") == ()
    assert parse_failure_locations("E   assert 1 == 2") == ()
    with pytest.raises(TypeError, match="details"):
        parse_failure_locations(5)


# --- building the evidence ----------------------------------------------


def test_build_joins_outcomes_with_coverage() -> None:
    evidence = build_coverage_evidence(sample_execution())

    assert evidence.repository_head == HEAD
    assert evidence.suite_status == "failed"
    assert evidence.coverage_available is True
    assert [item.name for item in evidence.tests] == [
        "test_add", "test_div", "test_shared", "test_skip",
    ]
    assert evidence.counts() == {
        "tests": 4, "failing": 1, "passing": 2, "with_coverage": 3,
    }

    (failing,) = evidence.failing_tests
    assert failing == CaseEvidence(
        classname="test_calc",
        name="test_div",
        outcome="failed",
        test_id="test_calc.py::test_div",
        message=MESSAGE,
        locations=LOCATIONS,
        covered=(("calc.py", (2, 6)), ("test_calc.py", (9,))),
    )

    passing, skipped = evidence.tests[0], evidence.tests[3]
    assert (passing.test_id, passing.locations) == ("test_calc.py::test_add", ())
    assert passing.covered == (("calc.py", (2,)), ("test_calc.py", (5,)))
    assert (skipped.test_id, skipped.covered, skipped.message) == (None, (), "later")


def test_spectrum_counts_failing_and_passing_tests_per_line() -> None:
    evidence = build_coverage_evidence(sample_execution())
    assert evidence.spectrum == (
        LineSpectrum("calc.py", 2, 1, 2),
        LineSpectrum("calc.py", 6, 1, 0),
        LineSpectrum("test_calc.py", 9, 1, 0),
    )


def test_errors_count_as_failing() -> None:
    execution = make_execution(
        [CaseResult("test_a", "test_e", "error", 0.0, "boom", "test_a.py:3: RuntimeError")],
        [CoverageRecord("test_a.py::test_e", (("test_a.py", (3,)),))],
    )
    evidence = build_coverage_evidence(execution)
    assert [(t.outcome, t.locations) for t in evidence.failing_tests] == [
        ("error", (("test_a.py", 3),))
    ]
    assert evidence.spectrum == (LineSpectrum("test_a.py", 3, 1, 0),)


def test_build_without_coverage_keeps_the_failure_evidence() -> None:
    execution = make_execution(
        [CaseResult("test_calc", "test_div", "failed", 0.1, MESSAGE, DETAILS)]
    )
    evidence = build_coverage_evidence(execution)

    assert evidence.coverage_available is False
    assert evidence.spectrum == ()
    (failing,) = evidence.failing_tests
    assert (failing.test_id, failing.covered, failing.locations) == (None, (), LOCATIONS)


@pytest.mark.parametrize("status", ["no_tests", "timeout", "error", "passed"])
def test_build_for_a_run_without_results(status: str) -> None:
    evidence = build_coverage_evidence(make_execution(status=status))
    assert evidence == CoverageEvidence(HEAD, status, False, (), ())
    assert evidence.counts() == {"tests": 0, "failing": 0, "passing": 0, "with_coverage": 0}


def test_build_rejects_a_non_execution() -> None:
    with pytest.raises(TypeError, match="SuiteExecution"):
        build_coverage_evidence({"status": "failed"})


# --- the stage contract -------------------------------------------------


def test_stage_implements_the_stage_protocol() -> None:
    assert isinstance(CoverageEvidenceStage(artefact_store=MemoryArtefactStore()), Stage)


def test_s5_position_in_the_default_pipeline() -> None:
    definition = build_default_pipeline_definition()
    assert definition.dependencies_for("S5") == ("S4",)
    assert "S5" in definition.dependencies_for("S8")
    assert EXECUTION_INPUT_KEY == "S4.test_execution.json"


def test_run_publishes_one_evidence_artefact() -> None:
    store = MemoryArtefactStore()
    context = s5_context(store, sample_execution())
    result = CoverageEvidenceStage(artefact_store=store).run(context)

    assert isinstance(result, StageResult)
    assert result.signal is None
    assert result.cost == Cost()
    assert len(result.outputs) == 1

    ref = result.outputs[0]
    assert (ref.job_id, ref.stage_id, ref.name, ref.iteration) == (
        JOB, "S5", COVERAGE_EVIDENCE_NAME, 0,
    )
    assert ref.media_type == COVERAGE_EVIDENCE_MEDIA_TYPE

    document = json.loads(store.read(ref))
    assert document["schema_version"] == COVERAGE_EVIDENCE_SCHEMA_VERSION
    assert document["repository_head"] == HEAD
    assert document["suite_status"] == "failed"
    assert document["coverage_available"] is True
    assert document["counts"] == {
        "tests": 4, "failing": 1, "passing": 2, "with_coverage": 3,
    }
    assert document["failing_tests"] == [{"classname": "test_calc", "name": "test_div"}]
    assert document["tests"][1] == {
        "classname": "test_calc",
        "name": "test_div",
        "outcome": "failed",
        "test_id": "test_calc.py::test_div",
        "message": MESSAGE,
        "locations": [
            {"path": "test_calc.py", "line": 9},
            {"path": "calc.py", "line": 6},
            {"path": "pkg/mod.py", "line": 4},
        ],
        "covered": {"calc.py": [2, 6], "test_calc.py": [9]},
    }
    assert document["spectrum"][0] == {"path": "calc.py", "line": 2, "failed": 1, "passed": 2}


def test_running_twice_gives_identical_output() -> None:
    store = MemoryArtefactStore()
    context = s5_context(store, sample_execution())
    stage = CoverageEvidenceStage(artefact_store=store)

    first = stage.run(context)
    first_bytes = store.read(first.outputs[0])
    second = stage.run(context)

    assert second.outputs == first.outputs
    assert store.read(second.outputs[0]) == first_bytes


def test_run_without_tests_gives_empty_evidence() -> None:
    store = MemoryArtefactStore()
    context = s5_context(store, make_execution(status="no_tests"))
    ref = CoverageEvidenceStage(artefact_store=store).run(context).outputs[0]

    assert decode_coverage_evidence(store.read(ref)) == CoverageEvidence(
        HEAD, "no_tests", False, (), ()
    )


# --- stage failures -----------------------------------------------------


def test_missing_input_is_permanent() -> None:
    stage = CoverageEvidenceStage(artefact_store=MemoryArtefactStore())
    context = StageContext(job_id=JOB, stage_id="S5", iteration=0)
    with pytest.raises(PermanentStageError, match=EXECUTION_INPUT_KEY):
        stage.run(context)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"not json", "not valid JSON"),
        (b"{}", "schema version"),
        (b'{"schema_version": 1}', "malformed"),
    ],
)
def test_invalid_s4_artefact_is_permanent(content: bytes, message: str) -> None:
    store = MemoryArtefactStore()
    context = s5_context(store, sample_execution())
    store.items[context.inputs[EXECUTION_INPUT_KEY].uri] = content

    with pytest.raises(PermanentStageError, match=message):
        CoverageEvidenceStage(artefact_store=store).run(context)


def test_store_write_failure_is_transient() -> None:
    store = MemoryArtefactStore()
    context = s5_context(store, sample_execution())
    store.write_error = OSError("disk is busy")

    with pytest.raises(TransientStageError, match="Could not store"):
        CoverageEvidenceStage(artefact_store=store).run(context)


def test_constructor_and_run_validation() -> None:
    with pytest.raises(TypeError, match="ArtefactStore"):
        CoverageEvidenceStage(artefact_store=object())
    with pytest.raises(TypeError, match="StageContext"):
        CoverageEvidenceStage(artefact_store=MemoryArtefactStore()).run({"job_id": JOB})


# --- artefact decoding --------------------------------------------------


def _valid_document() -> dict:
    return json.loads(encode_coverage_evidence(CoverageEvidence(HEAD, "no_tests", False, (), ())))


def test_encode_and_decode_round_trip() -> None:
    evidence = build_coverage_evidence(sample_execution())
    content = encode_coverage_evidence(evidence)

    assert decode_coverage_evidence(content) == evidence
    assert encode_coverage_evidence(decode_coverage_evidence(content)) == content


@pytest.mark.parametrize("content", [b"not json", b"\xff\xfe", b"[]", b"null"])
def test_decode_rejects_content_that_is_not_a_json_object(content: bytes) -> None:
    with pytest.raises(PermanentStageError):
        decode_coverage_evidence(content)


def test_decode_rejects_an_unknown_schema_version() -> None:
    document = {**_valid_document(), "schema_version": 99}
    with pytest.raises(PermanentStageError, match="schema version"):
        decode_coverage_evidence(json.dumps(document).encode("utf-8"))


@pytest.mark.parametrize(
    "change",
    [
        {"repository_head": ""},
        {"suite_status": "weird"},
        {"coverage_available": "yes"},
        {"tests": {}},
        {"tests": ["test_a"]},
        {"tests": [{"classname": "a", "name": "b", "outcome": "maybe"}]},
        {"tests": [{"classname": "a", "name": "b", "outcome": "failed", "test_id": 5}]},
        {"tests": [{"classname": "a", "name": "b", "outcome": "failed",
                    "locations": [{"path": "a.py", "line": 0}]}]},
        {"tests": [{"classname": "a", "name": "b", "outcome": "failed",
                    "covered": {"a.py": ["1"]}}]},
        {"spectrum": [{"path": "a.py", "line": 1, "failed": -1, "passed": 0}]},
        {"spectrum": ["a.py"]},
    ],
)
def test_decode_rejects_a_malformed_document(change: dict) -> None:
    document = {**_valid_document(), **change}
    with pytest.raises(PermanentStageError, match="malformed"):
        decode_coverage_evidence(json.dumps(document).encode("utf-8"))


def test_decode_and_encode_reject_wrong_types() -> None:
    with pytest.raises(TypeError, match="bytes"):
        decode_coverage_evidence("{}")
    with pytest.raises(TypeError, match="CoverageEvidence"):
        encode_coverage_evidence({"suite_status": "passed"})


# --- the data flow from S1 to S5 ----------------------------------------


def test_full_chain_from_s1_to_s5_on_a_repository_with_a_defect(tmp_path: Path) -> None:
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
        # Every stage receives exactly the outputs of its declared dependencies.
        assert {ref.stage_id for ref in inputs} == set(definition.dependencies_for(stage_id))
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
    s3 = run(
        StaticEvidenceStage(artefact_store=store, analyzers=[BuiltinAnalyzer()]), "S3", s1, s2
    )
    s4 = run(TestExecutionStage(artefact_store=store, timeout_seconds=60), "S4", s1)
    s5 = run(CoverageEvidenceStage(artefact_store=store), "S5", s4)

    assert [f"{ref.stage_id}.{ref.name}" for ref in (s1, s2, s3, s4, s5)] == [
        "S1.repository_manifest.json",
        "S2.repository_structure.json",
        "S3.initial_evidence.json",
        "S4.test_execution.json",
        "S5.coverage_evidence.json",
    ]

    manifest = decode_manifest(store.read(s1))
    structure = decode_structure(store.read(s2))
    static = decode_evidence(store.read(s3))
    execution = decode_execution(store.read(s4))
    evidence = decode_coverage_evidence(store.read(s5))

    # All five artefacts describe the same checkout.
    assert {
        manifest.head_commit, structure.head_commit, static.repository_head,
        execution.repository_head, evidence.repository_head,
    } == {HEAD}
    assert {symbol.qualified_name for symbol in structure.symbols} >= {"add", "div"}

    assert execution.status == "failed"
    assert (execution.counts()["passed"], execution.counts()["failed"]) == (1, 1)

    assert evidence.suite_status == "failed"
    assert evidence.coverage_available is True
    (failing,) = evidence.failing_tests
    assert (failing.name, failing.test_id) == ("test_div", "test_calc.py::test_div")
    assert ("calc.py", 6) in failing.locations
    assert dict(failing.covered)["calc.py"] == (6,)
    assert LineSpectrum("calc.py", 6, 1, 0) in evidence.spectrum

    passing = next(item for item in evidence.tests if item.name == "test_add")
    assert dict(passing.covered)["calc.py"] == (2,)
    # Every covered or reported path is a file of the S1 manifest.
    listed = {item.path for item in manifest.files}
    assert {path for item in evidence.tests for path, _ in item.covered} <= listed
    assert {path for path, _ in failing.locations} <= listed
