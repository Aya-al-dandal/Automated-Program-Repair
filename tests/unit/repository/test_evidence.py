from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Sequence

import pytest

from apr.repository.intake import inspect_repository
from apr.repository.evidence import (
    build_initial_evidence,
    parse_pyright_json,
    parse_ruff_json,
    parse_traceback_frames,
)
from apr.contracts.errors import PermanentStageError


HEAD = "c" * 40


class FakeGit:
    def __init__(self, paths: str) -> None:
        self.paths = paths

    def __call__(self, arguments: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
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


def inspection(root: Path):
    (root / "app.py").write_text("def run():\n    pass\n", encoding="utf-8")
    return inspect_repository(root, git_runner=FakeGit("app.py\0"))


def test_parse_ruff_diagnostic(tmp_path: Path) -> None:
    result = parse_ruff_json(json.dumps([{
        "filename": str(tmp_path / "app.py"),
        "code": "F401",
        "message": "unused import",
        "location": {"row": 2, "column": 1},
    }]), root=tmp_path)
    assert len(result) == 1
    assert (result[0].tool, result[0].rule, result[0].path) == ("ruff", "F401", "app.py")
    assert result[0].line == 2


def test_parse_pyright_diagnostic_converts_zero_based_position(tmp_path: Path) -> None:
    result = parse_pyright_json(json.dumps({
        "generalDiagnostics": [{
            "file": str(tmp_path / "app.py"),
            "severity": "error",
            "message": "Unknown name",
            "rule": "reportUndefinedVariable",
            "range": {"start": {"line": 0, "character": 4}},
        }]
    }), root=tmp_path)
    assert (result[0].line, result[0].column) == (1, 5)
    assert result[0].severity == "error"


def test_traceback_keeps_only_checkout_frames(tmp_path: Path) -> None:
    trace = (
        'Traceback (most recent call last):\n'
        f'  File "{tmp_path / "app.py"}", line 7, in run\n'
        '    broken()\n'
        '  File "/outside/library.py", line 2, in call\n'
        '    pass\n'
    )
    frames = parse_traceback_frames(trace, root=tmp_path)
    assert len(frames) == 1
    assert (frames[0].path, frames[0].line, frames[0].function) == ("app.py", 7, "run")


def test_build_evidence_preserves_head_and_provenance(tmp_path: Path) -> None:
    repo = inspection(tmp_path)
    evidence = build_initial_evidence(
        repo,
        ruff_output=json.dumps([{
            "filename": str(tmp_path / "app.py"),
            "code": "E501",
            "message": "line too long",
            "location": {"row": 1, "column": 1},
        }]),
    )
    assert evidence.repository_head == HEAD
    assert evidence.diagnostics[0].source == "ruff"


def test_rejects_malformed_tool_json(tmp_path: Path) -> None:
    with pytest.raises(PermanentStageError, match="Invalid Ruff JSON"):
        parse_ruff_json("{", root=tmp_path)


def test_rejects_outside_absolute_diagnostic_path(tmp_path: Path) -> None:
    payload = json.dumps([{
        "filename": str(tmp_path.parent / "outside.py"),
        "code": "F821",
        "message": "undefined",
        "location": {"row": 1, "column": 1},
    }])
    with pytest.raises(PermanentStageError, match="outside repository"):
        parse_ruff_json(payload, root=tmp_path)
