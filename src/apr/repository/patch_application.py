"""Patch application for stage S16.

A candidate patch is a unified diff.  It is applied in memory to the files
of an inspected checkout, so the checkout itself is never written to and a
patch is applied completely or not at all.  The result is published as an
archive: the patched clean copy that later stages unpack and test.

A patch that cannot be applied is a result about the patch, not a failure
of the stage: it is reported as rejected, with a reason from a closed set.

No code of the repository is imported or run.  Changed Python files are
only parsed, to reject patches that do not even compile.
"""
from __future__ import annotations

import ast
import hashlib
import io
import os
import re
import shutil
import tarfile
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from apr.repository.intake import RepositoryInspection
from apr.repository.static_analysis import _checkout_root, _read_verified

STATUSES = ("applied", "rejected")
ACTIONS = ("modified", "created", "deleted")
REASONS = (
    "empty_patch",
    "malformed_patch",
    "unsupported_patch",
    "unsafe_path",
    "duplicate_file",
    "missing_file",
    "file_exists",
    "not_text",
    "context_mismatch",
    "ambiguous_context",
    "syntax_error",
    "too_large",
)
MAX_PATCH_BYTES = 1_000_000
MAX_CHANGED_FILES = 100
MAX_FILE_BYTES = 2_000_000

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_UNSUPPORTED = (
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
    "similarity index ",
    "old mode ",
    "new mode ",
    "GIT binary patch",
    "Binary files ",
)


class PatchRejected(Exception):
    """The patch cannot be applied; reason is one of REASONS."""

    def __init__(self, reason: str, detail: str) -> None:
        if reason not in REASONS:
            raise ValueError(f"Unknown rejection reason: {reason!r}")
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True, slots=True)
class Hunk:
    """One hunk: lines are (tag, text) pairs with the tag ' ', '+' or '-'."""

    old_start: int
    lines: tuple[tuple[str, str], ...]
    new_no_newline: bool = False


@dataclass(frozen=True, slots=True)
class FilePatch:
    """The hunks for one file.  A path of None stands for /dev/null."""

    old_path: str | None
    new_path: str | None
    hunks: tuple[Hunk, ...]


def is_safe_path(path: object) -> bool:
    """Return whether a path stays inside the checkout and outside .git."""
    if not isinstance(path, str) or not path or "\\" in path or "\x00" in path:
        return False
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts) or ":" in parts[0]:
        return False
    return parts[0] != ".git"


def _header_path(raw: str, line_number: int) -> str | None:
    path = raw.split("\t")[0].strip()
    if path == "/dev/null":
        return None
    if path.startswith(("a/", "b/")):
        path = path[2:]
    if not is_safe_path(path):
        raise PatchRejected("unsafe_path", f"Line {line_number}: path {path!r} is not allowed")
    return path


def _parse_hunk(lines: list[str], index: int) -> tuple[Hunk, int]:
    header = _HUNK_HEADER.match(lines[index])
    if header is None:
        raise PatchRejected("malformed_patch", f"Line {index + 1}: invalid hunk header")
    old_count = 1 if header.group(2) is None else int(header.group(2))
    new_count = 1 if header.group(4) is None else int(header.group(4))
    start = index
    index += 1
    body: list[tuple[str, str]] = []
    old_seen = new_seen = 0
    new_no_newline = False
    while old_seen < old_count or new_seen < new_count:
        if index >= len(lines):
            raise PatchRejected(
                "malformed_patch", f"Line {start + 1}: the hunk is shorter than its header says"
            )
        line = lines[index]
        index += 1
        if line.startswith("\\"):
            # "\ No newline at end of file" belongs to the line before it.
            if not body:
                raise PatchRejected("malformed_patch", f"Line {index}: misplaced marker")
            new_no_newline = new_no_newline or body[-1][0] != "-"
            continue
        # Some tools strip the single space of an empty context line.
        tag, text = (" ", "") if line == "" else (line[0], line[1:])
        if tag not in " +-":
            raise PatchRejected("malformed_patch", f"Line {index}: unexpected line in a hunk")
        old_seen += tag != "+"
        new_seen += tag != "-"
        body.append((tag, text))
    if old_seen != old_count or new_seen != new_count:
        raise PatchRejected(
            "malformed_patch", f"Line {start + 1}: the hunk does not match its header"
        )
    while index < len(lines) and lines[index].startswith("\\"):
        new_no_newline = new_no_newline or body[-1][0] != "-"
        index += 1
    return Hunk(int(header.group(1)), tuple(body), new_no_newline), index


def parse_unified_diff(text: str) -> tuple[FilePatch, ...]:
    """Parse a unified diff, as written by git diff or diff -u.

    Raises PatchRejected for an empty, malformed or unsupported patch.
    Renames, copies, mode changes and binary patches are not supported.
    """
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    if not text.strip():
        raise PatchRejected("empty_patch", "The patch is empty")
    lines = text.replace("\r\n", "\n").split("\n")
    if lines[-1] == "":
        # The newline that ends the patch is not a line of its own.
        lines.pop()
    patches: list[FilePatch] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith(_UNSUPPORTED):
            raise PatchRejected(
                "unsupported_patch", f"Line {index + 1}: {line[:40]!r} is not supported"
            )
        if not line.startswith("--- "):
            if line.startswith(("@@", "+++ ")):
                raise PatchRejected(
                    "malformed_patch", f"Line {index + 1}: hunk without a file header"
                )
            index += 1
            continue
        if index + 1 >= len(lines) or not lines[index + 1].startswith("+++ "):
            raise PatchRejected("malformed_patch", f"Line {index + 1}: missing +++ line")
        old_path = _header_path(line[4:], index + 1)
        new_path = _header_path(lines[index + 1][4:], index + 2)
        header_line = index + 1
        index += 2
        hunks: list[Hunk] = []
        while index < len(lines) and lines[index].startswith("@@"):
            hunk, index = _parse_hunk(lines, index)
            hunks.append(hunk)
        if not hunks or (old_path is None and new_path is None):
            raise PatchRejected(
                "malformed_patch", f"Line {header_line}: the file header has no usable hunks"
            )
        patches.append(FilePatch(old_path, new_path, tuple(hunks)))
    if not patches:
        raise PatchRejected("malformed_patch", "The patch contains no file changes")
    return tuple(patches)


def _locate(old: list[str], before: list[str], expected: int, cursor: int, where: str) -> int:
    """Return the index at which a hunk applies.

    The stated position is tried first.  Otherwise the removed and context
    lines must occur exactly once in the rest of the file.
    """
    if not before:
        if cursor <= expected <= len(old):
            return expected
        raise PatchRejected("context_mismatch", f"{where} lies outside the file")
    size = len(before)
    if expected >= cursor and old[expected : expected + size] == before:
        return expected
    found = [at for at in range(cursor, len(old) - size + 1) if old[at : at + size] == before]
    if not found:
        raise PatchRejected("context_mismatch", f"{where} does not match the file")
    if len(found) > 1:
        raise PatchRejected("ambiguous_context", f"{where} matches {len(found)} places")
    return found[0]


def _apply_file(
    path: str, original: bytes | None, patch: FilePatch
) -> tuple[bytes | None, int, int, int]:
    """Return the new content (None when deleted), added, removed, offset."""
    try:
        text = (original or b"").decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PatchRejected("not_text", f"{path} is not UTF-8 text") from exc
    newline = "\r\n" if "\r\n" in text else "\n"
    old = text.replace("\r\n", "\n").split("\n")
    ends_with_newline = old[-1] == ""
    if ends_with_newline:
        old.pop()
    result: list[str] = []
    cursor = added = removed = offset = 0
    for hunk in patch.hunks:
        before = [line for tag, line in hunk.lines if tag != "+"]
        expected = hunk.old_start - 1 if before else hunk.old_start
        position = _locate(
            old, before, max(expected, 0), cursor, f"{path}: the hunk at line {hunk.old_start}"
        )
        result.extend(old[cursor:position])
        result.extend(line for tag, line in hunk.lines if tag != "-")
        cursor = position + len(before)
        offset = max(offset, abs(position - max(expected, 0)))
        added += sum(tag == "+" for tag, _ in hunk.lines)
        removed += sum(tag == "-" for tag, _ in hunk.lines)
    if cursor == len(old):
        # The last hunk reaches the end of the file and decides how it ends.
        ends_with_newline = not patch.hunks[-1].new_no_newline
    result.extend(old[cursor:])
    if patch.new_path is None:
        if result:
            raise PatchRejected("context_mismatch", f"{path}: the deletion leaves content behind")
        return None, added, removed, offset
    content = newline.join(result) + (newline if ends_with_newline and result else "")
    return content.encode("utf-8"), added, removed, offset


def _sha256(content: bytes | None) -> str | None:
    return None if content is None else hashlib.sha256(content).hexdigest()


@dataclass(frozen=True, slots=True)
class FileChange:
    """What the patch did to one file.  offset is how far a hunk had to be
    moved from its stated line."""

    path: str
    action: str
    sha256_before: str | None
    sha256_after: str | None
    added: int
    removed: int
    hunks: int
    offset: int = 0

    @classmethod
    def from_dict(cls, data: object) -> FileChange:
        if not isinstance(data, dict):
            raise TypeError("change must be an object")
        if not is_safe_path(data["path"]):
            raise ValueError("change path must be a relative path inside the checkout")
        if data["action"] not in ACTIONS:
            raise ValueError(f"Unknown action: {data['action']!r}")
        for name in ("sha256_before", "sha256_after"):
            if data[name] is not None and (not isinstance(data[name], str) or not data[name]):
                raise ValueError(f"{name} must be a non-empty string or null")
        for name in ("added", "removed", "hunks", "offset"):
            value = data[name]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        return cls(**{name: data[name] for name in cls.__slots__})


def apply_patch(
    files: Mapping[str, bytes],
    diff: str,
    *,
    max_changed_files: int = MAX_CHANGED_FILES,
    max_file_bytes: int = MAX_FILE_BYTES,
    check_syntax: bool = True,
) -> tuple[dict[str, bytes], tuple[FileChange, ...]]:
    """Apply a unified diff to files held in memory.

    Returns the new files and one FileChange per touched file.  The given
    mapping is not modified, so a rejected patch leaves nothing behind.
    Raises PatchRejected when the patch cannot be applied as a whole.
    """
    if not isinstance(diff, str):
        raise TypeError("diff must be a string")
    if len(diff.encode("utf-8", "replace")) > MAX_PATCH_BYTES:
        raise PatchRejected("too_large", f"The patch exceeds {MAX_PATCH_BYTES} bytes")
    patches = parse_unified_diff(diff)
    if len(patches) > max_changed_files:
        raise PatchRejected("too_large", f"The patch touches more than {max_changed_files} files")

    result = dict(files)
    changes: list[FileChange] = []
    for patch in patches:
        path = patch.new_path or patch.old_path or ""
        if patch.old_path and patch.new_path and patch.old_path != patch.new_path:
            raise PatchRejected("unsupported_patch", f"{patch.old_path}: renames are not supported")
        if any(change.path == path for change in changes):
            raise PatchRejected("duplicate_file", f"{path} is patched more than once")
        original = files.get(path)
        if patch.old_path is None:
            if original is not None:
                raise PatchRejected("file_exists", f"{path} already exists")
            if any(other.startswith(f"{path}/") or path.startswith(f"{other}/") for other in files):
                raise PatchRejected("unsafe_path", f"{path} collides with an existing path")
        elif original is None:
            raise PatchRejected("missing_file", f"{path} is not a file of the repository")
        content, added, removed, offset = _apply_file(path, original, patch)
        if content is None:
            del result[path]
            action = "deleted"
        else:
            if len(content) > max_file_bytes:
                raise PatchRejected("too_large", f"{path} would exceed {max_file_bytes} bytes")
            if check_syntax and path.endswith(".py"):
                _check_python(path, content)
            result[path] = content
            action = "created" if original is None else "modified"
        changes.append(
            FileChange(
                path, action, _sha256(original), _sha256(content), added, removed,
                len(patch.hunks), offset,
            )
        )
    if result == dict(files):
        raise PatchRejected("empty_patch", "The patch changes nothing")
    return result, tuple(sorted(changes, key=lambda change: change.path))


def _check_python(path: str, content: bytes) -> None:
    try:
        ast.parse(content.decode("utf-8"), filename=path)
    except SyntaxError as exc:
        raise PatchRejected("syntax_error", f"{path}:{exc.lineno}: {exc.msg}") from exc
    except ValueError as exc:
        raise PatchRejected("syntax_error", f"{path}: {exc}") from exc


# --- the patched clean copy ------------------------------------------------


def build_copy_archive(files: Mapping[str, bytes], executable: frozenset[str] = frozenset()) -> bytes:
    """Pack files into a tar archive whose bytes depend only on the files."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as archive:
        for path in sorted(files):
            if not is_safe_path(path):
                raise ValueError(f"Unsafe path: {path!r}")
            member = tarfile.TarInfo(path)
            member.size = len(files[path])
            member.mode = 0o755 if path in executable else 0o644
            archive.addfile(member, io.BytesIO(files[path]))
    return buffer.getvalue()


def _members(archive: bytes) -> Iterator[tuple[str, bytes, bool]]:
    if not isinstance(archive, (bytes, bytearray)):
        raise TypeError("archive must be bytes")
    try:
        with tarfile.open(fileobj=io.BytesIO(bytes(archive)), mode="r:") as opened:
            for member in opened.getmembers():
                if not member.isfile() or not is_safe_path(member.name):
                    raise ValueError(f"Archive member is not allowed: {member.name!r}")
                handle = opened.extractfile(member)
                yield member.name, b"" if handle is None else handle.read(), bool(member.mode & 0o100)
    except tarfile.TarError as exc:
        raise ValueError(f"Not a valid copy archive: {exc}") from exc


def read_copy_archive(archive: bytes) -> dict[str, bytes]:
    """Return the files of a patched copy.  Raises ValueError for an archive
    that holds anything but regular files inside the copy."""
    return {path: content for path, content, _ in _members(archive)}


def extract_copy(archive: bytes, destination: str | Path) -> Path:
    """Unpack a patched copy into a new directory.

    The archive is checked completely before anything is written, and the
    files appear under destination only when all of them were written.  A
    failure removes what was written and leaves no destination behind.
    """
    target = Path(destination)
    if target.exists():
        raise FileExistsError(f"Destination already exists: {target}")
    members = list(_members(archive))
    partial = target.with_name(f"{target.name}.partial")
    if partial.exists():
        shutil.rmtree(partial)
    try:
        partial.mkdir(parents=True)
        for path, content, executable in members:
            output = partial / path
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(content)
            if executable:
                output.chmod(0o755)
        os.replace(partial, target)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return target


@dataclass(frozen=True, slots=True)
class PatchApplication:
    """The outcome of applying one candidate patch to one checkout."""

    repository_head: str
    status: str
    reason: str = ""
    detail: str = ""
    patch_sha256: str = ""
    changes: tuple[FileChange, ...] = ()
    copy_sha256: str | None = None
    copy_files: int = 0
    repository_dirty: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: object) -> PatchApplication:
        if not isinstance(data, dict):
            raise TypeError("application must be an object")
        status, reason = data["status"], data.get("reason", "")
        if status not in STATUSES:
            raise ValueError(f"Unknown status: {status!r}")
        if (status == "rejected") != (reason in REASONS) or (status == "applied" and reason != ""):
            raise ValueError("reason does not fit the status")
        for name in ("repository_head", "patch_sha256"):
            if not isinstance(data[name], str) or not data[name]:
                raise ValueError(f"{name} must be a non-empty string")
        if not isinstance(data.get("detail", ""), str):
            raise ValueError("detail must be a string")
        changes = data.get("changes", [])
        if not isinstance(changes, list):
            raise ValueError("changes must be a list")
        copy_sha256 = data.get("copy_sha256")
        copy_files = data.get("copy_files", 0)
        if isinstance(copy_files, bool) or not isinstance(copy_files, int) or copy_files < 0:
            raise ValueError("copy_files must be a non-negative integer")
        if (status == "applied") != (isinstance(copy_sha256, str) and bool(copy_sha256)):
            raise ValueError("copy_sha256 is required exactly when the patch was applied")
        if status == "rejected" and (changes or copy_sha256 is not None):
            raise ValueError("a rejected patch has no changes and no copy")
        dirty = data.get("repository_dirty", False)
        if not isinstance(dirty, bool):
            raise ValueError("repository_dirty must be a boolean")
        return cls(
            repository_head=data["repository_head"],
            status=status,
            reason=reason,
            detail=data.get("detail", ""),
            patch_sha256=data["patch_sha256"],
            changes=tuple(FileChange.from_dict(change) for change in changes),
            copy_sha256=copy_sha256,
            copy_files=copy_files,
            repository_dirty=dirty,
        )


def apply_to_clean_copy(
    inspection: RepositoryInspection, diff: str
) -> tuple[PatchApplication, bytes | None]:
    """Apply a patch to a clean copy of an inspected checkout.

    Returns the outcome and, when the patch was applied, the archive of the
    patched copy.  The checkout is only read.  Raises a stage error when a
    listed file is gone or no longer has the inspected content.
    """
    if not isinstance(diff, str):
        raise TypeError("diff must be a string")
    root = _checkout_root(inspection)
    files = {item.path: _read_verified(root, item) for item in inspection.files}
    common = {
        "repository_head": inspection.head_commit,
        "patch_sha256": hashlib.sha256(diff.encode("utf-8", "replace")).hexdigest(),
        "repository_dirty": inspection.is_dirty,
    }
    try:
        patched, changes = apply_patch(files, diff)
    except PatchRejected as exc:
        return PatchApplication(status="rejected", reason=exc.reason, detail=exc.detail, **common), None
    executable = frozenset(
        path for path in patched if path in files and os.access(root / path, os.X_OK)
    )
    archive = build_copy_archive(patched, executable)
    application = PatchApplication(
        status="applied",
        changes=changes,
        copy_sha256=hashlib.sha256(archive).hexdigest(),
        copy_files=len(patched),
        **common,
    )
    return application, archive
