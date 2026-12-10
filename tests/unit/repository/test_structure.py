from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Sequence

import pytest

from apr.repository.intake import inspect_repository
from apr.repository.structure import analyze_repository_structure
from apr.contracts.errors import PermanentStageError


HEAD = "b" * 40


class FakeGit:
    def __init__(self, paths: str) -> None:
        self.paths = paths

    def __call__(self, arguments: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        if command == ("rev-parse", "--show-toplevel"):
            output = str(cwd)
        elif command == ("rev-parse", "--verify", "HEAD"):
            output = HEAD
        elif command == ("status", "--porcelain=v1", "--untracked-files=all"):
            output = ""
        elif command == ("ls-files", "--cached", "--others", "--exclude-standard", "-z"):
            output = self.paths
        else:
            raise AssertionError(f"Unexpected git command: {command}")
        return subprocess.CompletedProcess(command, 0, output, "")


def prepare(root: Path, paths: str):
    return inspect_repository(root, git_runner=FakeGit(paths))


def test_extracts_functions_classes_imports_and_calls(tmp_path: Path) -> None:
    source = (
        "import os as operating_system\n"
        "from pathlib import Path\n"
        "\n"
        "class Worker:\n"
        "    def run(self, value):\n"
        "        return helper(value)\n"
        "\n"
        "def helper(value):\n"
        "    return Path(value).name\n"
    )
    (tmp_path / "module.py").write_text(source, encoding="utf-8")
    result = analyze_repository_structure(prepare(tmp_path, "module.py\0"))

    assert result.modules == ("module.py",)
    assert [(s.qualified_name, s.kind) for s in result.symbols] == [
        ("Worker", "class"), ("Worker.run", "function"), ("helper", "function")
    ]
    assert [(i.module, i.imported_name, i.alias) for i in result.imports] == [
        ("os", None, "operating_system"), ("pathlib", "Path", None)
    ]
    assert [(c.caller, c.callee) for c in result.calls] == [
        ("Worker.run", "helper"), ("helper", "Path")
    ]


def test_reports_syntax_error_and_continues(tmp_path: Path) -> None:
    (tmp_path / "broken.py").write_text("def unfinished(:\n", encoding="utf-8")
    (tmp_path / "good.py").write_text("def ready():\n    return 1\n", encoding="utf-8")
    result = analyze_repository_structure(prepare(tmp_path, "broken.py\0good.py\0"))

    assert result.modules == ("good.py",)
    assert len(result.parse_failures) == 1
    assert result.parse_failures[0].path == "broken.py"
    assert result.parse_failures[0].line == 1


def test_ignores_non_python_files(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("not Python", encoding="utf-8")
    result = analyze_repository_structure(prepare(tmp_path, "README.md\0"))
    assert result.modules == ()
    assert result.symbols == ()


def test_rejects_non_inspection_input() -> None:
    with pytest.raises(TypeError, match="RepositoryInspection"):
        analyze_repository_structure(object())  # type: ignore[arg-type]


def test_rejects_missing_repository_root(tmp_path: Path) -> None:
    (tmp_path / "sample.py").write_text("x = 1\n", encoding="utf-8")
    inspection = prepare(tmp_path, "sample.py\0")
    (tmp_path / "sample.py").unlink()
    with pytest.raises(PermanentStageError, match="no longer available"):
        analyze_repository_structure(inspection)


def test_nested_definitions_keep_qualified_names(tmp_path: Path) -> None:
    (tmp_path / "nested.py").write_text(
        "class Outer:\n"
        "    class Inner:\n"
        "        async def work(self):\n"
        "            return 1\n",
        encoding="utf-8",
    )
    result = analyze_repository_structure(prepare(tmp_path, "nested.py\0"))
    assert [item.qualified_name for item in result.symbols] == [
        "Outer", "Outer.Inner", "Outer.Inner.work"
    ]
    assert result.symbols[-1].kind == "async_function"
