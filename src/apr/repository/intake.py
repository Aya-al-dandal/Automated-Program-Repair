"""Safe, read-only inspection of a local Git repository."""
from __future__ import annotations
import hashlib
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence
from apr.contracts.errors import PermanentStageError, TransientStageError

GitRunner = Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]]

# A Git command that runs longer than this is reported as a transient failure.
GIT_TIMEOUT_SECONDS = 60

# The inspected repository is untrusted. "core.fsmonitor" may name a program
# that "git status" would start, so it is switched off for every command.
_SAFE_GIT_OPTIONS = ("-c", "core.fsmonitor=false")


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@dataclass(frozen=True)
class RepositoryFile:
    """Stable summary of one file included in a repository snapshot."""
    path: str
    size_bytes: int
    sha256: str

    @property
    def is_python(self) -> bool:
        return self.path.endswith(".py")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dictionary."""
        return {"path": self.path, "size_bytes": self.size_bytes, "sha256": self.sha256}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RepositoryFile:
        """Rebuild a RepositoryFile from a dictionary."""
        if not isinstance(data, dict):
            raise TypeError("file data must be a dictionary")
        path, size, digest = data["path"], data["size_bytes"], data["sha256"]
        if not isinstance(path, str) or not path:
            raise ValueError("path must be a non-empty string")
        if not _is_count(size):
            raise ValueError("size_bytes must be a non-negative integer")
        if not isinstance(digest, str) or not digest:
            raise ValueError("sha256 must be a non-empty string")
        return cls(path=path, size_bytes=size, sha256=digest)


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

    @property
    def total_size_bytes(self) -> int:
        return sum(item.size_bytes for item in self.files)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dictionary."""
        return {
            "root": self.root,
            "head_commit": self.head_commit,
            "is_dirty": self.is_dirty,
            "files": [item.to_dict() for item in self.files],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RepositoryInspection:
        """Rebuild a RepositoryInspection from a dictionary."""
        if not isinstance(data, dict):
            raise TypeError("inspection data must be a dictionary")
        root, head, dirty, files = (
            data["root"], data["head_commit"], data["is_dirty"], data["files"],
        )
        if not isinstance(root, str) or not root:
            raise ValueError("root must be a non-empty string")
        if not isinstance(head, str) or not head:
            raise ValueError("head_commit must be a non-empty string")
        if not isinstance(dirty, bool):
            raise ValueError("is_dirty must be a boolean")
        if not isinstance(files, (list, tuple)):
            raise ValueError("files must be a list")
        return cls(
            root=root, head_commit=head, is_dirty=dirty,
            files=tuple(RepositoryFile.from_dict(item) for item in files),
        )


def _default_git_runner(arguments: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    # GIT_OPTIONAL_LOCKS=0 stops "git status" from refreshing the index on disk,
    # so the inspection does not write into the checkout.
    environment = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    return subprocess.run(
        ["git", *_SAFE_GIT_OPTIONS, *arguments], cwd=cwd, check=False,
        capture_output=True, text=True, encoding="utf-8", errors="surrogateescape",
        timeout=GIT_TIMEOUT_SECONDS, env=environment,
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
    Symlinks and paths resolving outside the checkout are rejected. A tracked
    file that was deleted from the working tree is left out of the snapshot;
    is_dirty is True in that case.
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
        if not candidate.exists():
            # Tracked in the index but deleted from the working tree.
            continue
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
        try:
            content = resolved.read_bytes()
        except OSError as exc:
            raise TransientStageError(f"Repository file could not be read: {relative}") from exc
        digest = hashlib.sha256(content).hexdigest()
        inspected.append(RepositoryFile(path=relative, size_bytes=len(content), sha256=digest))
    return RepositoryInspection(
        root=str(root), head_commit=head, is_dirty=bool(status.strip()), files=tuple(inspected)
    )
