"""Tests for stage S3 (static analysis and initial evidence)."""
from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Sequence

import pytest

from apr.contracts.artefacts import ArtefactRef
from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.contracts.stages import Cost, Stage, StageContext, StageResult
from apr.infrastructure.filesystem_artefact_store import FilesystemArtefactStore
from apr.orchestration.default_pipeline import build_default_pipeline_definition
from apr.repository.evidence import (
    Diagnostic,
    InitialEvidence,
    ToolRun,
    TracebackFrame,
    build_initial_evidence,
    parse_pyright_json,
    parse_ruff_json,
    parse_traceback_exception,
    parse_traceback_frames,
)
from apr.repository.intake import inspect_repository
from apr.repository.static_analysis import (
    BUILTIN_TOOL,
    AnalysisResult,
    BuiltinAnalyzer,
    PyrightAnalyzer,
    RuffAnalyzer,
    default_analyzers,
)
from apr.repository.structure import analyze_repository_structure
from apr.stages.s1_repository_preparation import RepositoryPreparationStage
from apr.stages.s2_repository_structure import (
    RepositoryStructureStage,
    decode_structure,
    encode_structure,
)
from apr.stages.s3_static_evidence import (
    EVIDENCE_MEDIA_TYPE,
    EVIDENCE_NAME,
    EVIDENCE_SCHEMA_VERSION,
    MANIFEST_INPUT_KEY,
    STRUCTURE_INPUT_KEY,
    StaticEvidenceStage,
    decode_evidence,
    encode_evidence,
)

HEAD = "d" * 40
JOB = "job-1"
SOURCE = (
    "import os\n"
    "\n"
    "\n"
    "class Worker:\n"
    "    def run(self, value=[]):\n"
    "        return value\n"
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


def builtin(tmp_path: Path, files: dict) -> list[tuple[str, str, int]]:
    result = BuiltinAnalyzer().analyze(inspect(tmp_path, files))
    return [(item.path, item.rule, item.line) for item in result.diagnostics]


def prepare(tmp_path: Path, store, files: dict | None = None):
    """Create a checkout, run S1 and S2 on it and return (S3 context, root)."""
    root, git = make_checkout(tmp_path, {"app.py": SOURCE} if files is None else files)
    s1_context = StageContext(job_id=JOB, stage_id="S1", iteration=0)
    manifest = RepositoryPreparationStage(
        artefact_store=store, repository_locator=lambda job_id: root, git_runner=git
    ).run(s1_context).outputs[0]
    s2_context = StageContext(
        job_id=JOB, stage_id="S2", iteration=0, inputs={MANIFEST_INPUT_KEY: manifest}
    )
    structure = RepositoryStructureStage(artefact_store=store).run(s2_context).outputs[0]
    context = StageContext(
        job_id=JOB,
        stage_id="S3",
        iteration=0,
        inputs={MANIFEST_INPUT_KEY: manifest, STRUCTURE_INPUT_KEY: structure},
    )
    return context, root


def make_stage(store, **options) -> StaticEvidenceStage:
    options.setdefault("analyzers", [BuiltinAnalyzer()])
    return StaticEvidenceStage(artefact_store=store, **options)


def completed(returncode: int, stdout: str = "", stderr: str = ""):
    return lambda arguments, cwd: subprocess.CompletedProcess(
        list(arguments), returncode, stdout, stderr
    )


# --- the built-in analyser ----------------------------------------------


def test_builtin_reports_unused_import(tmp_path: Path) -> None:
    files = {"app.py": "import os\nimport sys\nimport a.b\nprint(sys.argv)\n"}
    assert builtin(tmp_path, files) == [
        ("app.py", "unused-import", 1), ("app.py", "unused-import", 3),
    ]


@pytest.mark.parametrize(
    "files",
    [
        {"app.py": "from a import b\n__all__ = ['b']\n"},
        {"pkg/__init__.py": "from a import b\n"},
        {"app.py": "from typing import Sequence\ndef f(x: 'Sequence[int]'):\n    return x\n"},
        {"app.py": "from __future__ import annotations\nfrom a import *\n"},
        {"app.py": "try:\n    import fast\nexcept ImportError:\n    fast = None\n"},
        {"app.py": "x = 1\nif x is None or x is not None:\n    pass\n"},
        {"app.py": "@overload\ndef f(): ...\n@overload\ndef f(): ...\n"},
        {"app.py": "def f(a=(), b=None, c=1):\n    if a:\n        return b\n    return c\n"},
    ],
)
def test_builtin_accepts_clean_code(tmp_path: Path, files: dict) -> None:
    assert builtin(tmp_path, files) == []


def test_builtin_reports_mutable_defaults(tmp_path: Path) -> None:
    files = {"app.py": "def f(a=[], b=dict(), *, c={}):\n    return a, b, c\n"}
    assert builtin(tmp_path, files) == [("app.py", "mutable-default", 1)] * 3


def test_builtin_reports_bare_except(tmp_path: Path) -> None:
    files = {"app.py": "try:\n    pass\nexcept:\n    pass\n"}
    assert builtin(tmp_path, files) == [("app.py", "bare-except", 3)]


def test_builtin_reports_none_comparison(tmp_path: Path) -> None:
    files = {"app.py": "x = 1\nif x == None or None != x:\n    pass\n"}
    assert builtin(tmp_path, files) == [("app.py", "none-comparison", 2)] * 2


def test_builtin_reports_redefinition(tmp_path: Path) -> None:
    files = {"app.py": "def f():\n    return 1\n\ndef f():\n    return 2\n"}
    assert builtin(tmp_path, files) == [("app.py", "redefinition", 4)]


def test_builtin_reports_unreachable_code(tmp_path: Path) -> None:
    files = {"app.py": "def f():\n    return 1\n    print('x')\n    print('y')\n"}
    assert builtin(tmp_path, files) == [("app.py", "unreachable-code", 3)]


def test_builtin_reports_syntax_error_and_continues(tmp_path: Path) -> None:
    files = {"broken.py": "def unfinished(:\n", "good.py": "import os\n"}
    result = BuiltinAnalyzer().analyze(inspect(tmp_path, files))

    assert [(d.path, d.rule, d.severity, d.line) for d in result.diagnostics] == [
        ("broken.py", "syntax-error", "error", 1),
        ("good.py", "unused-import", "warning", 1),
    ]
    assert result.tool == ToolRun(BUILTIN_TOOL, "ok", "2 Python files checked")
    assert all(d.tool == d.source == BUILTIN_TOOL for d in result.diagnostics)


def test_builtin_ignores_non_python_files(tmp_path: Path) -> None:
    result = BuiltinAnalyzer().analyze(inspect(tmp_path, {"README.md": "import os\n"}))
    assert result.diagnostics == ()
    assert result.tool.detail == "0 Python files checked"


def test_builtin_rejects_a_changed_file(tmp_path: Path) -> None:
    inspection = inspect(tmp_path, {"app.py": "x = 1\n"})
    (tmp_path / "repo" / "app.py").write_text("x = 2\n", encoding="utf-8")
    with pytest.raises(PermanentStageError, match="changed since"):
        BuiltinAnalyzer().analyze(inspection)


def test_builtin_rejects_a_removed_file(tmp_path: Path) -> None:
    inspection = inspect(tmp_path, {"app.py": "x = 1\n"})
    (tmp_path / "repo" / "app.py").unlink()
    with pytest.raises(PermanentStageError, match="no longer available"):
        BuiltinAnalyzer().analyze(inspection)


def test_builtin_rejects_a_non_inspection() -> None:
    with pytest.raises(TypeError, match="RepositoryInspection"):
        BuiltinAnalyzer().analyze(object())


# --- external analysers -------------------------------------------------


def test_missing_tool_is_reported_as_unavailable(tmp_path: Path) -> None:
    analyzer = RuffAnalyzer(executable="apr-no-such-tool")
    result = analyzer.analyze(inspect(tmp_path, {"app.py": "x = 1\n"}))
    assert result == AnalysisResult(
        ToolRun("ruff", "unavailable", "apr-no-such-tool is not installed")
    )


def test_ruff_output_is_normalised_and_limited_to_listed_files(tmp_path: Path) -> None:
    inspection = inspect(tmp_path, {"app.py": "import os\n"})
    root = tmp_path / "repo"
    seen: dict = {}

    def runner(arguments, cwd):
        seen["arguments"], seen["cwd"] = list(arguments), cwd
        payload = [
            {"filename": str(root / name), "code": "F401", "message": "unused",
             "location": {"row": 1, "column": 8}}
            for name in ("app.py", "not_listed.py")
        ]
        return subprocess.CompletedProcess(list(arguments), 0, json.dumps(payload), "")

    result = RuffAnalyzer(runner=runner).analyze(inspection)

    assert result.tool == ToolRun("ruff", "ok", "1 diagnostics")
    assert [(d.path, d.rule, d.line, d.column) for d in result.diagnostics] == [
        ("app.py", "F401", 1, 8)
    ]
    assert seen["cwd"] == root.resolve()
    assert seen["arguments"][:2] == ["ruff", "check"]
    assert {"--isolated", "--no-cache", "--no-fix"} <= set(seen["arguments"])


def test_pyright_exit_code_one_still_gives_diagnostics(tmp_path: Path) -> None:
    inspection = inspect(tmp_path, {"app.py": "x: int = 'a'\n"})
    payload = json.dumps({"generalDiagnostics": [{
        "file": str(tmp_path / "repo" / "app.py"), "severity": "error",
        "message": "bad type", "rule": "reportAssignmentType",
        "range": {"start": {"line": 0, "character": 9}},
    }]})

    result = PyrightAnalyzer(runner=completed(1, payload)).analyze(inspection)

    assert result.tool.status == "ok"
    assert [(d.tool, d.line, d.column, d.severity) for d in result.diagnostics] == [
        ("pyright", 1, 10, "error")
    ]


def _raising(error: Exception):
    def runner(arguments, cwd):
        raise error
    return runner


@pytest.mark.parametrize(
    ("runner", "detail"),
    [
        (completed(2, "", "warning\nerror: bad option"), "exit code 2: error: bad option"),
        (completed(3), "exit code 3: no output"),
        (completed(0, "not json"), "Invalid Ruff JSON output"),
        (completed(0, "{}"), "Ruff JSON output must be a list"),
        (_raising(subprocess.TimeoutExpired("ruff", 120)), "timed out"),
        (_raising(OSError("denied")), "could not start: denied"),
    ],
)
def test_tool_failures_are_reported_not_raised(tmp_path: Path, runner, detail) -> None:
    result = RuffAnalyzer(runner=runner).analyze(inspect(tmp_path, {"app.py": "x = 1\n"}))
    assert result.tool.status == "failed"
    assert detail in result.tool.detail
    assert result.diagnostics == ()


def test_external_analyzer_validates_its_options() -> None:
    with pytest.raises(ValueError, match="executable"):
        RuffAnalyzer(executable="")
    with pytest.raises(TypeError, match="runner"):
        RuffAnalyzer(runner="ruff")


def test_default_analyzers() -> None:
    assert [type(item) for item in default_analyzers()] == [BuiltinAnalyzer, RuffAnalyzer]


@pytest.mark.skipif(shutil.which("ruff") is None, reason="ruff is not installed")
def test_real_ruff_run(tmp_path: Path) -> None:
    result = RuffAnalyzer().analyze(inspect(tmp_path, {"app.py": "import os\n"}))
    assert result.tool.status == "ok"
    assert [(d.path, d.rule, d.line) for d in result.diagnostics] == [("app.py", "F401", 1)]


# --- evidence parsing ---------------------------------------------------


def test_ruff_syntax_error_and_lint_severity(tmp_path: Path) -> None:
    payload = json.dumps([
        {"filename": "app.py", "code": None, "message": "Expected ')'",
         "location": {"row": 3, "column": 1}},
        {"filename": "app.py", "code": "F401", "message": "unused"},
    ])
    result = parse_ruff_json(payload, root=tmp_path)
    assert [(d.rule, d.severity, d.line) for d in result] == [
        ("F401", "warning", 0), ("syntax-error", "error", 3),
    ]


@pytest.mark.parametrize(
    "record",
    [
        {"filename": "app.py", "location": "1:2"},
        {"filename": "app.py", "location": {"row": "1"}},
        {"filename": "app.py", "location": {"row": 1, "column": True}},
        {"filename": 7},
        "app.py",
    ],
)
def test_ruff_malformed_records_are_permanent(tmp_path: Path, record: object) -> None:
    with pytest.raises(PermanentStageError):
        parse_ruff_json(json.dumps([record]), root=tmp_path)


def test_pyright_missing_range_and_unknown_severity(tmp_path: Path) -> None:
    payload = json.dumps({"generalDiagnostics": [
        {"file": "app.py", "severity": "hint", "message": "m", "range": None},
    ]})
    result = parse_pyright_json(payload, root=tmp_path)
    assert [(d.line, d.column, d.severity, d.rule) for d in result] == [
        (0, 0, "information", "unknown")
    ]


@pytest.mark.parametrize(
    "document",
    [
        [],
        {"generalDiagnostics": [5]},
        {"generalDiagnostics": [{"file": "app.py", "range": []}]},
        {"generalDiagnostics": [{"file": "app.py", "range": {"start": {"line": "0"}}}]},
    ],
)
def test_pyright_malformed_output_is_permanent(tmp_path: Path, document: object) -> None:
    with pytest.raises(PermanentStageError):
        parse_pyright_json(json.dumps(document), root=tmp_path)


def test_traceback_frames_and_exception(tmp_path: Path) -> None:
    trace = (
        "Traceback (most recent call last):\n"
        '  File "<frozen runpy>", line 198, in _run_module_as_main\n'
        f'  File "{tmp_path / "a.py"}", line 3, in first\n'
        f'  File "{tmp_path / "b.py"}", line 9, in second\n'
        "    return 1 / value\n"
        "           ~~^~~~~~~\n"
        '  File "/usr/lib/python3/json.py", line 2, in loads\n'
        "    raise ValueError\n"
        "ZeroDivisionError: division by zero\n"
    )
    frames = parse_traceback_frames(trace, root=tmp_path)

    assert frames == (
        TracebackFrame("a.py", 3, "first", None),
        TracebackFrame("b.py", 9, "second", "return 1 / value"),
    )
    assert parse_traceback_exception(trace) == "ZeroDivisionError: division by zero"


@pytest.mark.parametrize(
    "text",
    ["", "ValueError: no traceback here", "Traceback (most recent call last):\n  File x\n"],
)
def test_traceback_exception_is_none_without_a_final_line(text: str) -> None:
    assert parse_traceback_exception(text) is None


def test_build_removes_duplicates_and_labels_symbols(tmp_path: Path) -> None:
    inspection = inspect(tmp_path, {"app.py": SOURCE})
    structure = analyze_repository_structure(inspection)
    finding = Diagnostic("t", "r", "m", "app.py", 6, 1, "warning", "t")
    outside = Diagnostic("t", "r", "m", "app.py", 1, 1, "warning", "t")
    trace = (
        "Traceback (most recent call last):\n"
        f'  File "{tmp_path / "repo" / "app.py"}", line 4, in <module>\n'
        "ValueError: bad value\n"
    )

    evidence = build_initial_evidence(
        inspection,
        structure=structure,
        diagnostics=[finding, finding, outside],
        tools=[ToolRun("t", "ok")],
        traceback=trace,
    )

    assert [(d.line, d.symbol) for d in evidence.diagnostics] == [
        (1, None), (6, "Worker.run"),
    ]
    assert [(f.line, f.symbol) for f in evidence.traceback_frames] == [(4, "Worker")]
    assert evidence.exception == "ValueError: bad value"
    assert evidence.tools == (ToolRun("t", "ok"),)
    assert InitialEvidence.from_dict(evidence.to_dict()) == evidence


def test_build_validates_its_arguments(tmp_path: Path) -> None:
    inspection = inspect(tmp_path, {"app.py": "x = 1\n"})
    with pytest.raises(TypeError, match="structure"):
        build_initial_evidence(inspection, structure=object())
    with pytest.raises(TypeError, match="diagnostics"):
        build_initial_evidence(inspection, diagnostics=["E501"])
    with pytest.raises(TypeError, match="tools"):
        build_initial_evidence(inspection, tools=["ruff"])


def test_tool_run_validates_its_fields() -> None:
    with pytest.raises(ValueError, match="status"):
        ToolRun("ruff", "maybe")
    with pytest.raises(ValueError, match="name"):
        ToolRun("", "ok")


# --- the stage contract -------------------------------------------------


def test_stage_implements_the_stage_protocol() -> None:
    assert isinstance(make_stage(MemoryArtefactStore()), Stage)


def test_s3_depends_on_s1_and_s2_in_the_default_pipeline() -> None:
    definition = build_default_pipeline_definition()
    assert definition.dependencies_for("S3") == ("S1", "S2")
    assert MANIFEST_INPUT_KEY == "S1.repository_manifest.json"
    assert STRUCTURE_INPUT_KEY == "S2.repository_structure.json"


def test_run_publishes_one_evidence_artefact(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context, _ = prepare(tmp_path, store)
    result = make_stage(store).run(context)

    assert isinstance(result, StageResult)
    assert result.signal is None
    assert result.cost == Cost()
    assert len(result.outputs) == 1

    ref = result.outputs[0]
    assert (ref.job_id, ref.stage_id, ref.name, ref.iteration) == (
        JOB, "S3", EVIDENCE_NAME, 0,
    )
    assert ref.media_type == EVIDENCE_MEDIA_TYPE


def test_evidence_content(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context, root = prepare(tmp_path, store)
    trace = (
        "Traceback (most recent call last):\n"
        f'  File "{root / "app.py"}", line 6, in run\n'
        "    return value\n"
        "ValueError: bad value\n"
    )
    seen: list[str] = []

    def locator(job_id: str) -> str:
        seen.append(job_id)
        return trace

    result = make_stage(store, failure_report_locator=locator).run(context)
    document = json.loads(store.read(result.outputs[0]))

    assert seen == [JOB]
    assert document["schema_version"] == EVIDENCE_SCHEMA_VERSION
    assert document["repository_head"] == HEAD
    assert document["diagnostic_count"] == 2
    assert document["diagnostics_by_severity"] == {
        "error": 0, "warning": 2, "information": 0,
    }
    assert [(d["rule"], d["line"], d["symbol"]) for d in document["diagnostics"]] == [
        ("unused-import", 1, None), ("mutable-default", 5, "Worker.run"),
    ]
    assert document["traceback_frame_count"] == 1
    assert document["traceback_frames"] == [{
        "path": "app.py", "line": 6, "function": "run",
        "source_line": "return value", "symbol": "Worker.run",
    }]
    assert document["exception"] == "ValueError: bad value"
    assert document["tools"] == [
        {"name": BUILTIN_TOOL, "status": "ok", "detail": "1 Python files checked"}
    ]


def test_unavailable_tool_does_not_fail_the_stage(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context, _ = prepare(tmp_path, store)
    analyzers = [BuiltinAnalyzer(), RuffAnalyzer(executable="apr-no-such-tool")]

    result = make_stage(store, analyzers=analyzers).run(context)
    evidence = decode_evidence(store.read(result.outputs[0]))

    assert [(t.name, t.status) for t in evidence.tools] == [
        (BUILTIN_TOOL, "ok"), ("ruff", "unavailable"),
    ]
    assert len(evidence.diagnostics) == 2


def test_stage_without_analyzers_or_report_gives_empty_evidence(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context, _ = prepare(tmp_path, store)
    result = make_stage(store, analyzers=[]).run(context)

    assert decode_evidence(store.read(result.outputs[0])) == InitialEvidence(
        repository_head=HEAD, diagnostics=(), traceback_frames=(),
    )


def test_running_twice_gives_identical_output(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context, _ = prepare(tmp_path, store)
    stage = make_stage(store)

    first = stage.run(context)
    first_bytes = store.read(first.outputs[0])
    second = stage.run(context)

    assert second.outputs == first.outputs
    assert store.read(second.outputs[0]) == first_bytes


def test_filesystem_store_and_next_stage_input_key(tmp_path: Path) -> None:
    store = FilesystemArtefactStore(tmp_path / "artefacts")
    context, _ = prepare(tmp_path, store)
    ref = make_stage(store).run(context).outputs[0]

    key = f"{ref.stage_id}.{ref.name}"
    assert key == "S3.initial_evidence.json"

    next_context = StageContext(job_id=JOB, stage_id="S8", iteration=0, inputs={key: ref})
    evidence = decode_evidence(store.read(next_context.inputs[key]))
    assert evidence.repository_head == HEAD


# --- stage failures -----------------------------------------------------


@pytest.mark.parametrize("missing", [MANIFEST_INPUT_KEY, STRUCTURE_INPUT_KEY])
def test_missing_input_is_permanent(tmp_path: Path, missing: str) -> None:
    store = MemoryArtefactStore()
    context, _ = prepare(tmp_path, store)
    inputs = {key: ref for key, ref in context.inputs.items() if key != missing}
    partial = StageContext(job_id=JOB, stage_id="S3", iteration=0, inputs=inputs)

    with pytest.raises(PermanentStageError, match=missing):
        make_stage(store).run(partial)


def test_inputs_from_different_checkouts_are_permanent(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context, _ = prepare(tmp_path, store)
    uri = context.inputs[STRUCTURE_INPUT_KEY].uri
    other = replace(decode_structure(store.items[uri]), head_commit="e" * 40)
    store.items[uri] = encode_structure(other)

    with pytest.raises(PermanentStageError, match="different checkouts"):
        make_stage(store).run(context)


def test_corrupt_structure_is_permanent(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context, _ = prepare(tmp_path, store)
    store.items[context.inputs[STRUCTURE_INPUT_KEY].uri] = b"not json"

    with pytest.raises(PermanentStageError, match="not valid JSON"):
        make_stage(store).run(context)


def test_failure_report_locator_errors(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context, _ = prepare(tmp_path, store)

    def broken(job_id: str) -> str:
        raise KeyError(job_id)

    def busy(job_id: str) -> str:
        raise TransientStageError("report is still being uploaded")

    with pytest.raises(PermanentStageError, match="Could not load"):
        make_stage(store, failure_report_locator=broken).run(context)
    with pytest.raises(TransientStageError, match="still being uploaded"):
        make_stage(store, failure_report_locator=busy).run(context)
    with pytest.raises(PermanentStageError, match="must be text"):
        make_stage(store, failure_report_locator=lambda job_id: 5).run(context)


def test_invalid_analyzer_result_is_permanent(tmp_path: Path) -> None:
    class Broken:
        def analyze(self, inspection):
            return []

    store = MemoryArtefactStore()
    context, _ = prepare(tmp_path, store)
    with pytest.raises(PermanentStageError, match="invalid result"):
        make_stage(store, analyzers=[Broken()]).run(context)


def test_store_write_failure_is_transient(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context, _ = prepare(tmp_path, store)
    store.write_error = OSError("disk is busy")

    with pytest.raises(TransientStageError, match="Could not store"):
        make_stage(store).run(context)


def test_constructor_validation() -> None:
    store = MemoryArtefactStore()
    with pytest.raises(TypeError, match="ArtefactStore"):
        StaticEvidenceStage(artefact_store=object())
    with pytest.raises(TypeError, match="analyzers"):
        StaticEvidenceStage(artefact_store=store, analyzers="ruff")
    with pytest.raises(TypeError, match="analyzers"):
        StaticEvidenceStage(artefact_store=store, analyzers=[object()])
    with pytest.raises(TypeError, match="failure_report_locator"):
        StaticEvidenceStage(artefact_store=store, failure_report_locator="trace")


def test_run_rejects_a_non_context() -> None:
    with pytest.raises(TypeError, match="StageContext"):
        make_stage(MemoryArtefactStore()).run({"job_id": JOB})


# --- artefact decoding --------------------------------------------------


def _valid_document() -> dict:
    return json.loads(encode_evidence(InitialEvidence(HEAD, (), ())))


@pytest.mark.parametrize("content", [b"not json", b"\xff\xfe", b"[]", b"null"])
def test_decode_rejects_content_that_is_not_a_json_object(content: bytes) -> None:
    with pytest.raises(PermanentStageError):
        decode_evidence(content)


def test_decode_rejects_an_unknown_schema_version() -> None:
    document = {**_valid_document(), "schema_version": 99}
    with pytest.raises(PermanentStageError, match="schema version"):
        decode_evidence(json.dumps(document).encode("utf-8"))


@pytest.mark.parametrize(
    "change",
    [
        {"repository_head": ""},
        {"exception": 5},
        {"diagnostics": {}},
        {"diagnostics": [{"tool": "t"}]},
        {"traceback_frames": [{"path": "a.py", "line": "1", "function": "f"}]},
        {"tools": [{"name": "t", "status": "maybe", "detail": ""}]},
    ],
)
def test_decode_rejects_a_malformed_document(change: dict) -> None:
    document = {**_valid_document(), **change}
    with pytest.raises(PermanentStageError, match="malformed"):
        decode_evidence(json.dumps(document).encode("utf-8"))


def test_decode_and_encode_reject_wrong_types() -> None:
    with pytest.raises(TypeError, match="bytes"):
        decode_evidence("{}")
    with pytest.raises(TypeError, match="InitialEvidence"):
        encode_evidence({"repository_head": HEAD})
