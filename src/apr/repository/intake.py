"""Safe, read-only inspection of a local Git repository."""
from __future__ import annotations
import hashlib
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence
from apr.contracts.errors import PermanentStageError, TransientStageError

GitRunner = Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]]

@dataclass(frozen=True)
class RepositoryFile:
    """Stable summary of one file included in a repository snapshot."""
    path: str
    size_bytes: int
    sha256: str
    @property
    def is_python(self) -> bool:
        return self.path.endswith(".py")

@dataclass(frozen=True)
class RepositoryInspection:
    """Read-only metadata collected from one identified checkout."""
    root: str
    head_commit: str
    is_dirty: bool
    files: tuple[RepositoryFile, ...]
    @property
    def python_files(self) -> tuple[RepositoryFile, ...]:
        return tuple(item for item in self.files if item.is_python)
    @property
    def file_count(self) -> int:
        return len(self.files)

def _default_git_runner(arguments: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *arguments], cwd=cwd, check=False, capture_output=True,
        text=True, encoding="utf-8", errors="surrogateescape",
    )

def _git(runner: GitRunner, arguments: Sequence[str], root: Path) -> str:
    try:
        result = runner(arguments, root)
    except subprocess.TimeoutExpired as exc:
        raise TransientStageError(f"Git command timed out: git {' '.join(arguments)}") from exc
    except OSError as exc:
        raise TransientStageError(f"Could not start Git: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "Git command failed").strip()
        raise PermanentStageError(f"Git command failed ({' '.join(arguments)}): {detail}")
    return result.stdout or ""

def _safe_relative_path(raw_path: str) -> str:
    path = Path(raw_path)
    if not raw_path or path.is_absolute():
        raise PermanentStageError("Git returned an empty or absolute file path")
    if any(part in ("", ".", "..") for part in path.parts):
        raise PermanentStageError(f"Unsafe repository path: {raw_path!r}")
    return path.as_posix()

def inspect_repository(
    repository: str | Path, *, max_files: int = 10_000,
    max_file_bytes: int = 2_000_000, git_runner: GitRunner | None = None,
) -> RepositoryInspection:
    """Inspect a Git checkout without executing or modifying repository files.

    The supplied path must be the repository root. Ignored files are excluded.
    Symlinks and paths resolving outside the checkout are rejected.
    """
    if not isinstance(max_files, int) or isinstance(max_files, bool) or max_files < 1:
        raise ValueError("max_files must be a positive integer")
    if not isinstance(max_file_bytes, int) or isinstance(max_file_bytes, bool) or max_file_bytes < 1:
        raise ValueError("max_file_bytes must be a positive integer")
    root = Path(repository).expanduser().resolve()
    if not root.exists() or not root.is_dir():
        raise PermanentStageError(f"Repository directory does not exist: {root}")
    runner = git_runner or _default_git_runner
    git_root_text = _git(runner, ["rev-parse", "--show-toplevel"], root).strip()
    if not git_root_text:
        raise PermanentStageError("Git did not identify a repository root")
    if Path(git_root_text).resolve() != root:
        raise PermanentStageError("The supplied path must be the Git repository root")
    head = _git(runner, ["rev-parse", "--verify", "HEAD"], root).strip()
    if not head:
        raise PermanentStageError("Repository has no valid HEAD commit")
    status = _git(runner, ["status", "--porcelain=v1", "--untracked-files=all"], root)
    raw_paths = _git(runner, ["ls-files", "--cached", "--others", "--exclude-standard", "-z"], root)
    paths = sorted({item for item in raw_paths.split("\0") if item})
    if len(paths) > max_files:
        raise PermanentStageError(f"Repository contains {len(paths)} files; limit is {max_files}")
    inspected: list[RepositoryFile] = []
    for raw_path in paths:
        relative = _safe_relative_path(raw_path)
        candidate = root / relative
        if candidate.is_symlink():
            raise PermanentStageError(f"Symlink entries are not supported: {relative}")
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise PermanentStageError(f"Repository file cannot be resolved: {relative}") from exc
        if not resolved.is_relative_to(root):
            raise PermanentStageError(f"Repository file escapes checkout: {relative}")
        if not resolved.is_file():
            continue
        size = resolved.stat().st_size
        if size > max_file_bytes:
            raise PermanentStageError(f"File exceeds {max_file_bytes} byte limit: {relative}")
        digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
        inspected.append(RepositoryFile(path=relative, size_bytes=size, sha256=digest))
    return RepositoryInspection(
        root=str(root), head_commit=head, is_dirty=bool(status.strip()), files=tuple(inspected)
    )
