from __future__ import annotations
import hashlib
import subprocess
from pathlib import Path
from typing import Sequence
import pytest
from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.repository.intake import inspect_repository

HEAD = "a" * 40

class FakeGit:
    def __init__(self, *, paths: str = "pkg.py\0README.md\0", dirty: str = "", toplevel: str | None = None):
        self.paths, self.dirty, self.toplevel = paths, dirty, toplevel
    def __call__(self, arguments: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        if command == ("rev-parse", "--show-toplevel"):
            output = self.toplevel or str(cwd)
        elif command == ("rev-parse", "--verify", "HEAD"):
            output = HEAD
        elif command == ("status", "--porcelain=v1", "--untracked-files=all"):
            output = self.dirty
        elif command == ("ls-files", "--cached", "--others", "--exclude-standard", "-z"):
            output = self.paths
        else:
            raise AssertionError(f"Unexpected git command: {command}")
        return subprocess.CompletedProcess(command, 0, output, "")

def make_repo(tmp_path: Path) -> Path:
    (tmp_path / "pkg.py").write_text("answer = 42\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("sample\n", encoding="utf-8")
    return tmp_path

def test_inspects_revision_files_and_hashes(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    result = inspect_repository(root, git_runner=FakeGit(dirty=" M pkg.py\n"))
    assert result.root == str(root.resolve())
    assert result.head_commit == HEAD
    assert result.is_dirty is True
    assert result.file_count == 2
    python_file = result.python_files[0]
    assert python_file.path == "pkg.py"
    assert python_file.sha256 == hashlib.sha256(b"answer = 42\n").hexdigest()

def test_excludes_files_not_reported_by_git(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    (root / "ignored.bin").write_bytes(b"not included")
    result = inspect_repository(root, git_runner=FakeGit(paths="pkg.py\0"))
    assert [item.path for item in result.files] == ["pkg.py"]

def test_rejects_non_repository_root(tmp_path: Path) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    with pytest.raises(PermanentStageError, match="repository root"):
        inspect_repository(nested, git_runner=FakeGit(toplevel=str(tmp_path)))

def test_rejects_file_count_limit(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    runner = FakeGit(paths="pkg.py\0README.md\0extra.py\0")
    with pytest.raises(PermanentStageError, match="limit"):
        inspect_repository(root, max_files=2, git_runner=runner)

def test_rejects_oversized_file(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    with pytest.raises(PermanentStageError, match="exceeds"):
        inspect_repository(root, max_file_bytes=2, git_runner=FakeGit(paths="README.md\0"))

def test_rejects_symlink_entries(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    link = root / "linked.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks are unavailable on this platform")
    with pytest.raises(PermanentStageError, match="Symlink"):
        inspect_repository(root, git_runner=FakeGit(paths="linked.txt\0"))

def test_git_timeout_is_transient(tmp_path: Path) -> None:
    make_repo(tmp_path)
    def timeout_runner(arguments: Sequence[str], cwd: Path):
        raise subprocess.TimeoutExpired(["git", *arguments], timeout=1)
    with pytest.raises(TransientStageError, match="timed out"):
        inspect_repository(tmp_path, git_runner=timeout_runner)

@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_rejects_invalid_limits(tmp_path: Path, value: object) -> None:
    with pytest.raises(ValueError):
        inspect_repository(tmp_path, max_files=value)  # type: ignore[arg-type]
