"""Tests for stage S4 (test discovery and execution)."""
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
from apr.repository.intake import inspect_repository
from apr.repository.suite_execution import (
    CaseResult,
    DiscoveredTest,
    RunOutput,
    SubprocessPytestRunner,
    SuiteExecution,
    SuiteRunner,
    build_execution,
    discover_tests,
    is_test_file,
    parse_junit_xml,
)
from apr.stages.s1_repository_preparation import RepositoryPreparationStage
from apr.stages.s4_test_execution import (
    EXECUTION_MEDIA_TYPE,
    EXECUTION_NAME,
    EXECUTION_SCHEMA_VERSION,
    MANIFEST_INPUT_KEY,
    TestExecutionStage,
    decode_execution,
    encode_execution,
)

HEAD = "d" * 40
JOB = "job-1"
PASSING = {"test_a.py": "def test_ok():\n    assert True\n"}
MIXED = (
    "import pytest\n"
    "\n"
    "\n"
    "def test_ok():\n"
    "    assert True\n"
    "\n"
    "\n"
    "def test_bad():\n"
    "    assert 1 == 2\n"
    "\n"
    "\n"
    "@pytest.mark.skip(reason='later')\n"
    "def test_skip():\n"
    "    pass\n"
    "\n"
    "\n"
    "@pytest.fixture\n"
    "def broken():\n"
    "    raise RuntimeError('boom')\n"
    "\n"
    "\n"
    "def test_err(broken):\n"
    "    pass\n"
)
OK_JUNIT = b'<testsuite><testcase classname="test_a" name="test_ok" time="0.5"/></testsuite>'
JUNIT = (
    b'<testsuites><testsuite name="pytest">'
    b'<testcase classname="test_a" name="test_ok" time="0.01"/>'
    b'<testcase classname="test_a" name="test_bad" time="0.02">'
    b'<failure message="assert 1 == 2">trace</failure></testcase>'
    b'<testcase classname="test_a" name="test_err" time="bad">'
    b'<error message="boom"/></testcase>'
    b'<testcase classname="test_a" name="test_skip">'
    b'<skipped message="later"/></testcase>'
    b"</testsuite></testsuites>"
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


class FakeRunner:
    """A SuiteRunner that returns a prepared result and records its calls."""

    def __init__(self, output) -> None:
        self.output = output
        self.calls: list[float] = []

    def run(self, inspection, *, timeout_seconds):
        self.calls.append(timeout_seconds)
        return self.output


def make_checkout(tmp_path: Path, files: dict) -> tuple[Path, FakeGit]:
    root = tmp_path / "repo"
    root.mkdir()
    for name, content in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root, FakeGit("".join(f"{name}\0" for name in files))


def inspect(tmp_path: Path, files: dict):
    root, git = make_checkout(tmp_path, files)
    return inspect_repository(root, git_runner=git)


def run_real(tmp_path: Path, files: dict, timeout: float = 60, **options) -> SuiteExecution:
    """Run the real pytest runner on a new checkout."""
    inspection = inspect(tmp_path, files)
    output = SubprocessPytestRunner(**options).run(inspection, timeout_seconds=timeout)
    return build_execution(inspection, discover_tests(inspection), output)


def prepare(tmp_path: Path, store, files: dict | None = None) -> StageContext:
    """Create a checkout, run S1 on it and return the S4 context."""
    root, git = make_checkout(tmp_path, PASSING if files is None else files)
    manifest = RepositoryPreparationStage(
        artefact_store=store, repository_locator=lambda job_id: root, git_runner=git
    ).run(StageContext(job_id=JOB, stage_id="S1", iteration=0)).outputs[0]
    return StageContext(
        job_id=JOB, stage_id="S4", iteration=0, inputs={MANIFEST_INPUT_KEY: manifest}
    )


def fake_output(**changes) -> RunOutput:
    values = dict(
        exit_code=1, timed_out=False, duration_seconds=1.23456, junit_xml=JUNIT,
        output_tail="1 failed", command=("python", "-m", "pytest"),
    )
    values.update(changes)
    return RunOutput(**values)


# --- discovery ----------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("test_a.py", True),
        ("pkg/a_test.py", True),
        ("tests/helper.py", False),
        ("conftest.py", False),
        ("testing.py", False),
        ("test_a.txt", False),
    ],
)
def test_is_test_file(path: str, expected: bool) -> None:
    assert is_test_file(path) is expected


def test_discovery_follows_pytest_naming_rules(tmp_path: Path) -> None:
    files = {
        "tests/test_a.py": (
            "def test_one():\n    pass\n\n"
            "async def test_two():\n    pass\n\n"
            "def helper():\n    pass\n\n"
            "class TestThing:\n"
            "    def test_m(self):\n        pass\n"
            "    def other(self):\n        pass\n\n"
            "class TestWithInit:\n"
            "    def __init__(self):\n        pass\n"
            "    def test_x(self):\n        pass\n\n"
            "class Other:\n"
            "    def test_y(self):\n        pass\n"
        ),
        "b_test.py": "def test_b():\n    pass\n",
        "conftest.py": "def test_in_conftest():\n    pass\n",
        "tests/test_broken.py": "def test_(:\n",
        "notes.txt": "def test_x(): pass\n",
    }

    assert discover_tests(inspect(tmp_path, files)) == (
        DiscoveredTest("b_test.py", "test_b", 1),
        DiscoveredTest("tests/test_a.py", "test_one", 1),
        DiscoveredTest("tests/test_a.py", "test_two", 4),
        DiscoveredTest("tests/test_a.py", "TestThing.test_m", 11),
    )


def test_discovery_does_not_import_test_files(tmp_path: Path) -> None:
    files = {"test_a.py": "raise SystemExit('imported')\ndef test_x():\n    pass\n"}
    assert [item.name for item in discover_tests(inspect(tmp_path, files))] == ["test_x"]


def test_discovery_rejects_a_changed_file(tmp_path: Path) -> None:
    inspection = inspect(tmp_path, PASSING)
    (tmp_path / "repo" / "test_a.py").write_text("def test_new():\n    pass\n", encoding="utf-8")
    with pytest.raises(PermanentStageError, match="changed since"):
        discover_tests(inspection)


# --- the JUnit report ---------------------------------------------------


def test_junit_outcomes_are_read() -> None:
    results = parse_junit_xml(JUNIT)
    assert [(c.name, c.outcome, c.duration_seconds, c.message) for c in results] == [
        ("test_ok", "passed", 0.01, None),
        ("test_bad", "failed", 0.02, "assert 1 == 2"),
        ("test_err", "error", 0.0, "boom"),
        ("test_skip", "skipped", 0.0, "later"),
    ]
    assert {c.classname for c in results} == {"test_a"}


def test_junit_message_falls_back_to_text_and_is_limited() -> None:
    content = b"<testsuite><testcase name='t'><failure>" + b"x" * 5000 + b"</failure></testcase></testsuite>"
    (case,) = parse_junit_xml(content)
    assert case.outcome == "failed"
    assert case.message == "x" * 2000


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"<testsuite", "not valid XML"),
        (b"", "not valid XML"),
        (b'<!DOCTYPE x [<!ENTITY a "b">]><testsuite/>', "document type"),
    ],
)
def test_junit_rejects_unusable_reports(content: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_junit_xml(content)


def test_junit_rejects_text() -> None:
    with pytest.raises(TypeError, match="bytes"):
        parse_junit_xml("<testsuite/>")


# --- turning a run into a result ----------------------------------------


@pytest.mark.parametrize(
    ("output", "status", "detail", "total"),
    [
        (fake_output(exit_code=0, junit_xml=OK_JUNIT), "passed", "", 1),
        (fake_output(), "failed", "", 4),
        (fake_output(junit_xml=None), "error", "exit code 1", 0),
        (fake_output(exit_code=5, junit_xml=None), "no_tests", "collected no tests", 0),
        (fake_output(exit_code=2), "error", "exit code 2", 4),
        (fake_output(exit_code=0, junit_xml=b"<broken"), "error", "not valid XML", 0),
        (fake_output(exit_code=None, timed_out=True, junit_xml=None), "timeout", "time limit", 0),
    ],
)
def test_build_execution_status(tmp_path: Path, output, status, detail, total) -> None:
    inspection = inspect(tmp_path, PASSING)
    execution = build_execution(inspection, discover_tests(inspection), output)

    assert execution.status == status
    assert detail in execution.detail
    assert execution.counts()["total"] == total
    assert execution.repository_head == HEAD
    assert execution.exit_code == output.exit_code
    assert execution.timed_out is output.timed_out
    assert execution.duration_seconds == 1.235
    assert execution.command == ("python", "-m", "pytest")


def test_build_execution_without_a_run(tmp_path: Path) -> None:
    execution = build_execution(inspect(tmp_path, {"app.py": "x = 1\n"}), (), None)
    assert (execution.status, execution.exit_code, execution.tests) == ("no_tests", None, ())
    assert "nothing was run" in execution.detail


def test_build_execution_validates_its_arguments(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="RepositoryInspection"):
        build_execution(object(), (), None)
    with pytest.raises(TypeError, match="RunOutput"):
        build_execution(inspect(tmp_path, PASSING), (), "passed")


def test_value_objects_validate_their_fields() -> None:
    with pytest.raises(ValueError, match="exit code"):
        RunOutput(exit_code=None, timed_out=False, duration_seconds=0.0)
    with pytest.raises(ValueError, match="duration_seconds"):
        RunOutput(exit_code=0, timed_out=False, duration_seconds=-1)
    with pytest.raises(ValueError, match="junit_xml"):
        RunOutput(exit_code=0, timed_out=False, duration_seconds=0.0, junit_xml="<x/>")
    with pytest.raises(ValueError, match="outcome"):
        CaseResult("a", "b", "maybe")
    with pytest.raises(ValueError, match="status"):
        SuiteExecution(HEAD, "weird", 0, False, 0.0, (), (), ())


# --- the real pytest runner ---------------------------------------------


def test_real_run_captures_every_outcome(tmp_path: Path) -> None:
    execution = run_real(tmp_path, {"test_sample.py": MIXED})

    assert execution.status == "failed"
    assert execution.exit_code == 1
    assert execution.timed_out is False
    assert execution.counts() == {
        "passed": 1, "failed": 1, "error": 1, "skipped": 1, "total": 4,
    }
    assert {(c.classname, c.name): c.outcome for c in execution.tests} == {
        ("test_sample", "test_ok"): "passed",
        ("test_sample", "test_bad"): "failed",
        ("test_sample", "test_skip"): "skipped",
        ("test_sample", "test_err"): "error",
    }
    assert [item.name for item in execution.discovered] == [
        "test_ok", "test_bad", "test_skip", "test_err",
    ]
    failed = next(c for c in execution.tests if c.outcome == "failed")
    assert failed.message and "assert" in failed.message
    assert execution.command[1:3] == ("-m", "pytest")
    assert "--junitxml=<report>" in execution.command
    assert "1 failed" in execution.output_tail


def test_real_run_of_a_passing_suite(tmp_path: Path) -> None:
    files = {
        "test_p.py": (
            "import pytest\n\n"
            "@pytest.mark.parametrize('value', [1, 2])\n"
            "def test_value(value):\n    assert value\n"
        )
    }
    execution = run_real(tmp_path, files)

    assert (execution.status, execution.exit_code) == ("passed", 0)
    assert execution.counts()["passed"] == 2
    assert len(execution.discovered) == 1


def test_real_run_is_stopped_at_the_time_limit(tmp_path: Path) -> None:
    files = {"test_slow.py": "import time\n\ndef test_slow():\n    time.sleep(120)\n"}
    execution = run_real(tmp_path, files, timeout=2)

    assert execution.status == "timeout"
    assert execution.timed_out is True
    assert execution.exit_code is None
    assert execution.tests == ()
    assert execution.duration_seconds < 60
    assert len(execution.discovered) == 1


def test_real_run_reports_a_suite_that_cannot_be_collected(tmp_path: Path) -> None:
    execution = run_real(tmp_path, {"test_broken.py": "def test_(:\n"})

    assert execution.status == "error"
    assert execution.exit_code == 2
    assert "exit code 2" in execution.detail
    assert execution.discovered == ()


def test_real_run_does_not_touch_the_checkout(tmp_path: Path) -> None:
    files = {
        "test_w.py": (
            "import os\n\n"
            "def test_write():\n"
            "    open('created.txt', 'w').close()\n"
            "    os.remove('test_w.py')\n"
            "    assert not os.path.exists('unlisted.txt')\n"
        )
    }
    root, git = make_checkout(tmp_path, files)
    inspection = inspect_repository(root, git_runner=git)
    (root / "unlisted.txt").write_text("not in the manifest", encoding="utf-8")

    output = SubprocessPytestRunner().run(inspection, timeout_seconds=60)

    assert output.exit_code == 0
    assert sorted(item.name for item in root.iterdir()) == ["test_w.py", "unlisted.txt"]


def test_real_run_hides_the_environment_of_the_parent(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("APR_TEST_SECRET", "do-not-leak")
    files = {
        "test_env.py": (
            "import os\n\n"
            "def test_env():\n"
            "    assert 'APR_TEST_SECRET' not in os.environ\n"
            "    assert os.path.isdir(os.environ['HOME'])\n"
        )
    }
    assert run_real(tmp_path, files).status == "passed"


def test_real_run_supports_the_src_layout(tmp_path: Path) -> None:
    files = {
        "src/pkg/__init__.py": "VALUE = 3\n",
        "tests/test_pkg.py": "from pkg import VALUE\n\ndef test_value():\n    assert VALUE == 3\n",
    }
    execution = run_real(tmp_path, files)
    assert (execution.status, execution.counts()["passed"]) == ("passed", 1)


def test_real_run_options(tmp_path: Path) -> None:
    files = {"test_two.py": "def test_one():\n    pass\n\ndef test_other():\n    pass\n"}
    execution = run_real(
        tmp_path, files, extra_arguments=("-k", "one"), max_output_chars=0
    )
    assert [c.name for c in execution.tests] == ["test_one"]
    assert execution.output_tail == ""
    assert execution.command[-2:] == ("-k", "one")


def test_real_run_rejects_a_changed_file(tmp_path: Path) -> None:
    inspection = inspect(tmp_path, PASSING)
    (tmp_path / "repo" / "test_a.py").write_text("def test_new():\n    pass\n", encoding="utf-8")
    with pytest.raises(PermanentStageError, match="changed since"):
        SubprocessPytestRunner().run(inspection, timeout_seconds=60)


def test_runner_that_cannot_start_is_transient(tmp_path: Path) -> None:
    runner = SubprocessPytestRunner(python="apr-no-such-python")
    with pytest.raises(TransientStageError, match="Could not run"):
        runner.run(inspect(tmp_path, PASSING), timeout_seconds=60)


def test_runner_validates_its_options(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="python"):
        SubprocessPytestRunner(python="")
    with pytest.raises(TypeError, match="extra_arguments"):
        SubprocessPytestRunner(extra_arguments="-x")
    with pytest.raises(ValueError, match="max_output_chars"):
        SubprocessPytestRunner(max_output_chars=-1)
    with pytest.raises(ValueError, match="timeout_seconds"):
        SubprocessPytestRunner().run(inspect(tmp_path, PASSING), timeout_seconds=0)
    assert isinstance(SubprocessPytestRunner(), SuiteRunner)


# --- the stage contract -------------------------------------------------


def test_stage_implements_the_stage_protocol() -> None:
    assert isinstance(TestExecutionStage(artefact_store=MemoryArtefactStore()), Stage)


def test_s4_depends_only_on_s1_in_the_default_pipeline() -> None:
    definition = build_default_pipeline_definition()
    assert definition.dependencies_for("S4") == ("S1",)
    assert MANIFEST_INPUT_KEY == "S1.repository_manifest.json"


def test_run_publishes_one_execution_artefact(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    runner = FakeRunner(fake_output())
    stage = TestExecutionStage(artefact_store=store, runner=runner, timeout_seconds=30)
    result = stage.run(prepare(tmp_path, store))

    assert isinstance(result, StageResult)
    assert result.signal is None
    assert result.cost == Cost()
    assert len(result.outputs) == 1
    assert runner.calls == [30.0]

    ref = result.outputs[0]
    assert (ref.job_id, ref.stage_id, ref.name, ref.iteration) == (
        JOB, "S4", EXECUTION_NAME, 0,
    )
    assert ref.media_type == EXECUTION_MEDIA_TYPE

    document = json.loads(store.read(ref))
    assert document["schema_version"] == EXECUTION_SCHEMA_VERSION
    assert document["repository_head"] == HEAD
    assert document["status"] == "failed"
    assert document["exit_code"] == 1
    assert document["timed_out"] is False
    assert document["duration_seconds"] == 1.235
    assert document["counts"] == {
        "passed": 1, "failed": 1, "error": 1, "skipped": 1, "total": 4,
    }
    assert document["discovered_count"] == 1
    assert document["discovered"] == [{"path": "test_a.py", "name": "test_ok", "line": 1}]
    assert document["tests"][1] == {
        "classname": "test_a", "name": "test_bad", "outcome": "failed",
        "duration_seconds": 0.02, "message": "assert 1 == 2", "details": "trace",
    }
    assert document["output_tail"] == "1 failed"


def test_failing_tests_and_timeouts_do_not_fail_the_stage(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    output = fake_output(exit_code=None, timed_out=True, junit_xml=None)
    stage = TestExecutionStage(artefact_store=store, runner=FakeRunner(output))

    execution = decode_execution(store.read(stage.run(prepare(tmp_path, store)).outputs[0]))

    assert (execution.status, execution.timed_out, execution.exit_code) == ("timeout", True, None)


def test_repository_without_test_files_is_not_run(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    runner = FakeRunner(fake_output())
    stage = TestExecutionStage(artefact_store=store, runner=runner)

    result = stage.run(prepare(tmp_path, store, {"app.py": "x = 1\n"}))
    execution = decode_execution(store.read(result.outputs[0]))

    assert runner.calls == []
    assert (execution.status, execution.tests, execution.discovered) == ("no_tests", (), ())


def test_running_twice_gives_identical_output(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context = prepare(tmp_path, store)
    stage = TestExecutionStage(artefact_store=store, runner=FakeRunner(fake_output()))

    first = stage.run(context)
    first_bytes = store.read(first.outputs[0])
    second = stage.run(context)

    assert second.outputs == first.outputs
    assert store.read(second.outputs[0]) == first_bytes


def test_real_runner_filesystem_store_and_next_stage_input_key(tmp_path: Path) -> None:
    store = FilesystemArtefactStore(tmp_path / "artefacts")
    context = prepare(tmp_path, store)
    ref = TestExecutionStage(artefact_store=store, timeout_seconds=60).run(context).outputs[0]

    key = f"{ref.stage_id}.{ref.name}"
    assert key == "S4.test_execution.json"

    next_context = StageContext(job_id=JOB, stage_id="S5", iteration=0, inputs={key: ref})
    execution = decode_execution(store.read(next_context.inputs[key]))
    assert (execution.status, execution.counts()["passed"]) == ("passed", 1)
    assert execution.repository_head == HEAD


# --- stage failures -----------------------------------------------------


def test_missing_manifest_is_permanent() -> None:
    stage = TestExecutionStage(artefact_store=MemoryArtefactStore(), runner=FakeRunner(None))
    context = StageContext(job_id=JOB, stage_id="S4", iteration=0)
    with pytest.raises(PermanentStageError, match=MANIFEST_INPUT_KEY):
        stage.run(context)


def test_corrupt_manifest_is_permanent(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context = prepare(tmp_path, store)
    store.items[context.inputs[MANIFEST_INPUT_KEY].uri] = b"not json"

    with pytest.raises(PermanentStageError):
        TestExecutionStage(artefact_store=store, runner=FakeRunner(None)).run(context)


def test_invalid_runner_result_is_permanent(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    stage = TestExecutionStage(artefact_store=store, runner=FakeRunner("passed"))
    with pytest.raises(PermanentStageError, match="invalid result"):
        stage.run(prepare(tmp_path, store))


def test_store_write_failure_is_transient(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context = prepare(tmp_path, store)
    store.write_error = OSError("disk is busy")
    stage = TestExecutionStage(artefact_store=store, runner=FakeRunner(fake_output()))

    with pytest.raises(TransientStageError, match="Could not store"):
        stage.run(context)


def test_constructor_validation() -> None:
    store = MemoryArtefactStore()
    with pytest.raises(TypeError, match="ArtefactStore"):
        TestExecutionStage(artefact_store=object())
    with pytest.raises(TypeError, match="runner"):
        TestExecutionStage(artefact_store=store, runner=object())
    for value in (0, -1, True, float("inf"), "5"):
        with pytest.raises(ValueError, match="timeout_seconds"):
            TestExecutionStage(artefact_store=store, timeout_seconds=value)


def test_run_rejects_a_non_context() -> None:
    stage = TestExecutionStage(artefact_store=MemoryArtefactStore())
    with pytest.raises(TypeError, match="StageContext"):
        stage.run({"job_id": JOB})


# --- artefact decoding --------------------------------------------------


def _valid_document() -> dict:
    execution = SuiteExecution(HEAD, "no_tests", None, False, 0.0, (), (), ())
    return json.loads(encode_execution(execution))


def test_encode_and_decode_round_trip(tmp_path: Path) -> None:
    inspection = inspect(tmp_path, PASSING)
    execution = build_execution(inspection, discover_tests(inspection), fake_output())
    content = encode_execution(execution)

    assert decode_execution(content) == execution
    assert encode_execution(decode_execution(content)) == content


@pytest.mark.parametrize("content", [b"not json", b"\xff\xfe", b"[]", b"null"])
def test_decode_rejects_content_that_is_not_a_json_object(content: bytes) -> None:
    with pytest.raises(PermanentStageError):
        decode_execution(content)


def test_decode_rejects_an_unknown_schema_version() -> None:
    document = {**_valid_document(), "schema_version": 99}
    with pytest.raises(PermanentStageError, match="schema version"):
        decode_execution(json.dumps(document).encode("utf-8"))


@pytest.mark.parametrize(
    "change",
    [
        {"repository_head": ""},
        {"status": "weird"},
        {"exit_code": "0"},
        {"timed_out": "no"},
        {"duration_seconds": -1},
        {"command": "pytest"},
        {"output_tail": None},
        {"discovered": [{"path": "a.py", "name": "t", "line": "1"}]},
        {"tests": {}},
        {"tests": [{"classname": "a", "name": "b", "outcome": "maybe"}]},
        {"tests": [{"name": "b", "outcome": "passed"}]},
    ],
)
def test_decode_rejects_a_malformed_document(change: dict) -> None:
    document = {**_valid_document(), **change}
    with pytest.raises(PermanentStageError, match="malformed"):
        decode_execution(json.dumps(document).encode("utf-8"))


def test_decode_and_encode_reject_wrong_types() -> None:
    with pytest.raises(TypeError, match="bytes"):
        decode_execution("{}")
    with pytest.raises(TypeError, match="SuiteExecution"):
        encode_execution({"status": "passed"})

# --- per-test coverage --------------------------------------------------


def test_real_run_records_the_lines_each_test_executes(tmp_path: Path) -> None:
    files = {
        "calc.py": "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    return a / b\n",
        "test_calc.py": (
            "from calc import add, div\n\n\n"
            "def test_add():\n    assert add(1, 2) == 3\n\n\n"
            "def test_div():\n    assert div(1, 0) == 0\n"
        ),
    }
    execution = run_real(tmp_path, files)

    assert execution.status == "failed"
    assert {record.test_id: dict(record.files) for record in execution.coverage} == {
        "test_calc.py::test_add": {"calc.py": (2,), "test_calc.py": (5,)},
        "test_calc.py::test_div": {"calc.py": (6,), "test_calc.py": (9,)},
    }
    failed = next(case for case in execution.tests if case.outcome == "failed")
    assert failed.details and "calc.py:6: ZeroDivisionError" in failed.details


def test_coverage_is_limited_to_listed_files(tmp_path: Path) -> None:
    from apr.repository.suite_execution import CoverageRecord

    inspection = inspect(tmp_path, PASSING)
    trace = b'{"test_a.py::test_ok": {"test_a.py": [2, 2, 1], "created.py": [1]}}'
    execution = build_execution(inspection, (), fake_output(trace_json=trace))

    assert execution.coverage == (
        CoverageRecord("test_a.py::test_ok", (("test_a.py", (1, 2)),)),
    )
    content = encode_execution(execution)
    assert json.loads(content)["coverage"] == [
        {"test": "test_a.py::test_ok", "files": {"test_a.py": [1, 2]}}
    ]
    assert decode_execution(content) == execution


@pytest.mark.parametrize(
    "trace",
    [b"not json", b"[]", b'{"t": []}', b'{"t": {"a.py": [0]}}', b'{"t": {"a.py": "1"}}'],
)
def test_unusable_coverage_record_is_ignored(tmp_path: Path, trace: bytes) -> None:
    execution = build_execution(inspect(tmp_path, PASSING), (), fake_output(trace_json=trace))
    assert execution.coverage == ()
    assert execution.status == "failed"


def test_documents_without_coverage_are_still_read() -> None:
    document = _valid_document()
    del document["coverage"]
    assert decode_execution(json.dumps(document).encode("utf-8")).coverage == ()


@pytest.mark.parametrize(
    "coverage",
    [{}, ["t"], [{"test": "", "files": {}}], [{"test": "t", "files": {"a.py": ["1"]}}]],
)
def test_decode_rejects_malformed_coverage(coverage: object) -> None:
    document = {**_valid_document(), "coverage": coverage}
    with pytest.raises(PermanentStageError, match="malformed"):
        decode_execution(json.dumps(document).encode("utf-8"))
