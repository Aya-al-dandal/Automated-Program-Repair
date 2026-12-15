"""Tests for stage S16 (patch application) and for its place after S1."""
from __future__ import annotations

import difflib
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Sequence

import pytest

from apr.contracts.artefacts import ArtefactRef
from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.contracts.stages import Stage, StageContext
from apr.infrastructure.filesystem_artefact_store import FilesystemArtefactStore
from apr.orchestration.default_pipeline import build_default_pipeline_definition
from apr.repository.intake import inspect_repository
from apr.repository.patch_application import (
    ACTIONS,
    MAX_PATCH_BYTES,
    REASONS,
    STATUSES,
    FileChange,
    PatchApplication,
    PatchRejected,
    apply_patch,
    apply_to_clean_copy,
    build_copy_archive,
    extract_copy,
    is_safe_path,
    parse_unified_diff,
    read_copy_archive,
)
from apr.stages.s1_repository_preparation import RepositoryPreparationStage, decode_manifest
from apr.stages.s16_patch_application import (
    APPLICATION_MEDIA_TYPE,
    APPLICATION_NAME,
    APPLICATION_SCHEMA_VERSION,
    COPY_MEDIA_TYPE,
    COPY_NAME,
    PATCH_INPUT_KEY,
    PATCH_MEDIA_TYPE,
    PATCH_NAME,
    CandidatePatch,
    PatchApplicationStage,
    decode_application,
    decode_candidate_patch,
    encode_application,
    encode_candidate_patch,
)

HEAD = "e" * 40
JOB = "job-1"
CALC = "def add(a, b):\n    return a + b\n\n\ndef div(a, b):\n    return a / b\n"
GUARD = '    if b == 0:\n        raise ValueError("b must not be zero")\n'
FIXED = CALC.replace("    return a / b\n", GUARD + "    return a / b\n")
FILES = {"calc.py": CALC.encode(), "README.md": b"# Demo\n"}
NO_NEWLINE = "\\ No newline at end of file\n"
PAIR = b"a = 1\nb = 2\n"


def sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def make_diff(path: str, before: str | None, after: str | None) -> str:
    """Return the unified diff that turns before into after (None: no file)."""
    lines = difflib.unified_diff(
        (before or "").splitlines(keepends=True),
        (after or "").splitlines(keepends=True),
        "/dev/null" if before is None else f"a/{path}",
        "/dev/null" if after is None else f"b/{path}",
    )
    return "".join(lines)


def hand(path: str, body: str) -> str:
    return f"--- a/{path}\n+++ b/{path}\n{body}"


FIX = make_diff("calc.py", CALC, FIXED)


def rejection(files, diff, **options) -> PatchRejected:
    with pytest.raises(PatchRejected) as caught:
        apply_patch(files, diff, **options)
    return caught.value


class FakeGit:
    def __init__(self, paths: str, status: str = "") -> None:
        self.paths = paths
        self.status = status

    def __call__(
        self, arguments: Sequence[str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        outputs = {
            ("rev-parse", "--show-toplevel"): str(cwd),
            ("rev-parse", "--verify", "HEAD"): HEAD,
            ("status", "--porcelain=v1", "--untracked-files=all"): self.status,
            ("ls-files", "--cached", "--others", "--exclude-standard", "-z"): self.paths,
        }
        if command not in outputs:
            raise AssertionError(f"Unexpected git command: {command}")
        return subprocess.CompletedProcess(command, 0, outputs[command], "")


class MemoryArtefactStore:
    """In-memory ArtefactStore used only by these tests."""

    def __init__(self) -> None:
        self.items: dict[str, bytes] = {}
        self.writes: list[str] = []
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
        self.writes.append(f"{stage_id}.{name}")
        return ref

    def read(self, ref: ArtefactRef) -> bytes:
        if self.read_error is not None:
            raise self.read_error
        if ref.uri not in self.items:
            raise FileNotFoundError(ref.uri)
        return self.items[ref.uri]


def make_repo(tmp_path: Path, files=None, status: str = "") -> tuple[Path, FakeGit]:
    files = FILES if files is None else files
    root = (tmp_path / "repo").resolve()
    for path, content in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return root, FakeGit("".join(f"{path}\0" for path in files), status)


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        item.relative_to(root).as_posix(): item.read_bytes()
        for item in root.rglob("*")
        if item.is_file()
    }


def patch_context(store, content: bytes, *, iteration: int = 0, name: str = PATCH_NAME):
    ref = store.write(
        job_id=JOB, stage_id="S15", name=name, iteration=iteration,
        content=content, media_type=PATCH_MEDIA_TYPE,
    )
    return StageContext(job_id=JOB, stage_id="S16", iteration=iteration, inputs={f"S15.{name}": ref})


def make_stage(store, root, git, **options) -> PatchApplicationStage:
    return PatchApplicationStage(
        artefact_store=store, repository_locator=lambda job_id: root, git_runner=git, **options
    )


def run_stage(store, root, git, diff: str, *, head: str | None = HEAD, iteration: int = 0):
    content = encode_candidate_patch(CandidatePatch(diff, head))
    context = patch_context(store, content, iteration=iteration)
    return make_stage(store, root, git).run(context)


def outcome(store, result) -> PatchApplication:
    return decode_application(store.read(result.outputs[0]))


APPLIED = PatchApplication(
    HEAD, "applied", "", "", "a" * 64,
    (FileChange("calc.py", "modified", "b" * 64, "c" * 64, 2, 0, 1, 0),),
    "d" * 64, 2, False,
)
REJECTED = PatchApplication(HEAD, "rejected", "context_mismatch", "calc.py: no match", "a" * 64)


# --- parsing ---------------------------------------------------------------


def test_closed_sets_are_stable():
    assert STATUSES == ("applied", "rejected")
    assert ACTIONS == ("modified", "created", "deleted")
    assert len(REASONS) == len(set(REASONS)) == 12


def test_parse_reads_paths_and_hunks():
    (patch,) = parse_unified_diff(FIX)
    assert (patch.old_path, patch.new_path) == ("calc.py", "calc.py")
    (hunk,) = patch.hunks
    assert hunk.old_start == 3
    assert [tag for tag, _ in hunk.lines] == [" ", " ", " ", "+", "+", " "]
    assert hunk.new_no_newline is False


def test_parse_reads_creation_and_deletion_headers():
    (created,) = parse_unified_diff(make_diff("new.py", None, "X = 1\n"))
    (deleted,) = parse_unified_diff(make_diff("README.md", "# Demo\n", None))
    assert (created.old_path, created.new_path) == (None, "new.py")
    assert (deleted.old_path, deleted.new_path) == ("README.md", None)


def test_parse_accepts_git_headers_and_trailing_text():
    text = (
        "diff --git a/calc.py b/calc.py\nindex 1111111..2222222 100644\n"
        + FIX
        + "-- \n2.43.0\n"
    )
    assert parse_unified_diff(text) == parse_unified_diff(FIX)


def test_parse_ignores_timestamps_after_the_path():
    text = FIX.replace("--- a/calc.py\n", "--- a/calc.py\t2026-01-01 10:00:00\n")
    assert parse_unified_diff(text) == parse_unified_diff(FIX)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("", "empty_patch"),
        ("  \n\n", "empty_patch"),
        ("hello\nworld\n", "malformed_patch"),
        ("--- a/x.py\n", "malformed_patch"),
        ("--- a/x.py\n+++ b/x.py\n", "malformed_patch"),
        ("@@ -1 +1 @@\n-a\n+b\n", "malformed_patch"),
        ("+++ b/x.py\n", "malformed_patch"),
        (hand("x.py", "@@ -1,2 +1,2 @@\n-a\n"), "malformed_patch"),
        (hand("x.py", "@@ bad @@\n"), "malformed_patch"),
        (hand("x.py", "@@ -1 +1 @@\n-a\n?b\n"), "malformed_patch"),
        (hand("x.py", "@@ -1 +1 @@\n" + NO_NEWLINE), "malformed_patch"),
        ("--- /dev/null\n+++ /dev/null\n@@ -0,0 +1 @@\n+a\n", "malformed_patch"),
        ("diff --git a/a.py b/b.py\nsimilarity index 100%\nrename from a.py\nrename to b.py\n", "unsupported_patch"),
        ("Binary files a/x.png and b/x.png differ\n", "unsupported_patch"),
        ("diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n", "unsupported_patch"),
        ("diff --git a/x.png b/x.png\nGIT binary patch\nliteral 0\n", "unsupported_patch"),
        (hand("../evil.py", "@@ -1 +1 @@\n-a\n+b\n"), "unsafe_path"),
        (hand(".git/config", "@@ -1 +1 @@\n-a\n+b\n"), "unsafe_path"),
        (hand("src/../../x.py", "@@ -1 +1 @@\n-a\n+b\n"), "unsafe_path"),
        ("--- /etc/passwd\n+++ /etc/passwd\n@@ -1 +1 @@\n-a\n+b\n", "unsafe_path"),
        ("--- C:/x.py\n+++ C:/x.py\n@@ -1 +1 @@\n-a\n+b\n", "unsafe_path"),
        ("--- a/x.py\n+++ b/dir\\x.py\n@@ -1 +1 @@\n-a\n+b\n", "unsafe_path"),
    ],
)
def test_parse_rejects(text, reason):
    with pytest.raises(PatchRejected) as caught:
        parse_unified_diff(text)
    assert caught.value.reason == reason
    assert caught.value.detail


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("a.py", True),
        ("src/pkg/a.py", True),
        (".github/x.yml", True),
        (".gitignore", True),
        ("a b.py", True),
        ("", False),
        ("/a", False),
        ("a//b", False),
        ("./a", False),
        ("a/../b", False),
        ("..", False),
        (".git/hooks/x", False),
        (".git", False),
        ("a\\b", False),
        ("C:/a", False),
        ("a\x00b", False),
        (5, False),
        (None, False),
    ],
)
def test_is_safe_path(path, expected):
    assert is_safe_path(path) is expected


def test_rejection_reasons_are_a_closed_set():
    with pytest.raises(ValueError):
        PatchRejected("whatever", "detail")
    assert str(PatchRejected("missing_file", "x.py")) == "missing_file: x.py"


@pytest.mark.parametrize("value", [None, 5, b"--- a/x"])
def test_text_must_be_a_string(value):
    with pytest.raises(TypeError):
        parse_unified_diff(value)
    with pytest.raises(TypeError):
        apply_patch(FILES, value)


# --- applying in memory ----------------------------------------------------


def test_apply_modifies_a_file_and_leaves_the_input_alone():
    before = dict(FILES)
    patched, changes = apply_patch(FILES, FIX)
    assert patched == {"calc.py": FIXED.encode(), "README.md": b"# Demo\n"}
    assert changes == (
        FileChange("calc.py", "modified", sha(CALC.encode()), sha(FIXED.encode()), 2, 0, 1, 0),
    )
    assert FILES == before


def test_apply_creates_a_file():
    patched, (change,) = apply_patch(FILES, make_diff("pkg/new.py", None, "X = 1\nY = 2\n"))
    assert patched["pkg/new.py"] == b"X = 1\nY = 2\n"
    assert (change.action, change.sha256_before, change.added) == ("created", None, 2)
    assert change.sha256_after == sha(b"X = 1\nY = 2\n")


def test_apply_deletes_a_file():
    patched, (change,) = apply_patch(FILES, make_diff("README.md", "# Demo\n", None))
    assert set(patched) == {"calc.py"}
    assert (change.action, change.sha256_after, change.removed) == ("deleted", None, 1)


def test_apply_handles_several_files_and_sorts_the_changes():
    diff = FIX + make_diff("a_new.py", None, "X = 1\n") + make_diff("README.md", "# Demo\n", None)
    patched, changes = apply_patch(FILES, diff)
    assert set(patched) == {"calc.py", "a_new.py"}
    assert [(change.path, change.action) for change in changes] == [
        ("README.md", "deleted"), ("a_new.py", "created"), ("calc.py", "modified"),
    ]


def test_apply_handles_several_hunks_in_one_file():
    before = "".join(f"l{number}\n" for number in range(1, 21))
    after = before.replace("l2\n", "two\n").replace("l19\n", "nineteen\nmore\n")
    patched, (change,) = apply_patch({"n.txt": before.encode()}, make_diff("n.txt", before, after))
    assert patched["n.txt"] == after.encode()
    assert (change.hunks, change.added, change.removed) == (2, 3, 2)


def test_apply_moves_a_hunk_whose_context_is_unique():
    shifted = "# one\n# two\n" + CALC
    patched, (change,) = apply_patch({"calc.py": shifted.encode()}, FIX)
    assert patched["calc.py"] == ("# one\n# two\n" + FIXED).encode()
    assert change.offset == 2


def test_apply_rejects_context_that_does_not_match():
    files = {"calc.py": CALC.replace("a / b", "a // b").encode()}
    assert rejection(files, FIX).reason == "context_mismatch"


def test_apply_rejects_ambiguous_context():
    diff = hand("dup.py", "@@ -10,2 +10,2 @@\n a = 1\n-b = 2\n+b = 3\n")
    assert rejection({"dup.py": PAIR * 2}, diff).reason == "ambiguous_context"


def test_apply_trusts_the_stated_line_when_it_matches():
    diff = hand("dup.py", "@@ -3,2 +3,2 @@\n a = 1\n-b = 2\n+b = 3\n")
    patched, (change,) = apply_patch({"dup.py": PAIR * 2}, diff)
    assert patched["dup.py"] == b"a = 1\nb = 2\na = 1\nb = 3\n"
    assert change.offset == 0


def test_apply_rejects_hunks_that_go_backwards():
    diff = hand("o.txt", "@@ -3 +3 @@\n-c\n+C\n@@ -1 +1 @@\n-a\n+A\n")
    assert rejection({"o.txt": b"a\nb\nc\nd\n"}, diff).reason == "context_mismatch"


def test_apply_inserts_without_context():
    files = {"n.txt": b"a\nb\nc\n"}
    patched, _ = apply_patch(files, hand("n.txt", "@@ -2,0 +3 @@\n+x\n"))
    assert patched["n.txt"] == b"a\nb\nx\nc\n"
    assert rejection(files, hand("n.txt", "@@ -9,0 +10 @@\n+x\n")).reason == "context_mismatch"


def test_apply_accepts_an_empty_context_line_without_its_space():
    diff = hand("e.py", "@@ -1,3 +1,3 @@\n a = 1\n\n-b = 2\n+b = 3\n")
    patched, _ = apply_patch({"e.py": b"a = 1\n\nb = 2\n"}, diff)
    assert patched["e.py"] == b"a = 1\n\nb = 3\n"


def test_apply_keeps_windows_line_endings():
    files = {"w.py": b"a = 1\r\nb = 2\r\n"}
    diff = hand("w.py", "@@ -1,2 +1,2 @@\n a = 1\n-b = 2\n+b = 3\n")
    for text in (diff, diff.replace("\n", "\r\n")):
        patched, _ = apply_patch(files, text)
        assert patched["w.py"] == b"a = 1\r\nb = 3\r\n"


@pytest.mark.parametrize(
    ("original", "body", "expected"),
    [
        (b"a = 1\nb = 2", " a = 1\n-b = 2\n" + NO_NEWLINE + "+b = 3\n" + NO_NEWLINE, b"a = 1\nb = 3"),
        (b"a = 1\nb = 2", " a = 1\n-b = 2\n" + NO_NEWLINE + "+b = 3\n", b"a = 1\nb = 3\n"),
        (b"a = 1\nb = 2\n", " a = 1\n-b = 2\n+b = 3\n" + NO_NEWLINE, b"a = 1\nb = 3"),
        (b"a = 1\nb = 2", "-a = 1\n+a = 0\n b = 2\n" + NO_NEWLINE, b"a = 0\nb = 2"),
    ],
)
def test_apply_follows_the_no_newline_marker(original, body, expected):
    patched, _ = apply_patch({"t.py": original}, hand("t.py", "@@ -1,2 +1,2 @@\n" + body))
    assert patched["t.py"] == expected


def test_apply_keeps_a_missing_final_newline_it_does_not_touch():
    files = {"t.py": b"a = 1\nb = 2\nc = 3\nd = 4"}
    patched, _ = apply_patch(files, hand("t.py", "@@ -1 +1 @@\n-a = 1\n+a = 0\n"))
    assert patched["t.py"] == b"a = 0\nb = 2\nc = 3\nd = 4"


def test_apply_rejects_unknown_existing_and_repeated_files():
    assert rejection(FILES, make_diff("nope.py", "a\n", "b\n")).reason == "missing_file"
    assert rejection(FILES, make_diff("calc.py", None, "X = 1\n")).reason == "file_exists"
    assert rejection(FILES, FIX + FIX).reason == "duplicate_file"


def test_apply_rejects_a_new_file_that_collides_with_a_path():
    files = {**FILES, "pkg/a.py": b""}
    assert rejection(files, make_diff("pkg", None, "x\n")).reason == "unsafe_path"
    assert rejection(files, make_diff("calc.py/x.py", None, "X = 1\n")).reason == "unsafe_path"


def test_apply_rejects_files_that_are_not_text():
    diff = hand("data.bin", "@@ -1 +1 @@\n-a\n+b\n")
    assert rejection({"data.bin": b"\xff\xfe\x00"}, diff).reason == "not_text"


def test_apply_rejects_python_that_does_not_compile():
    broken = make_diff("calc.py", CALC, CALC + "def broken(:\n    pass\n")
    error = rejection(FILES, broken)
    assert error.reason == "syntax_error"
    assert error.detail.startswith("calc.py:7")
    patched, _ = apply_patch(FILES, broken, check_syntax=False)
    assert patched["calc.py"].endswith(b"pass\n")


def test_apply_checks_the_syntax_of_python_files_only():
    patched, _ = apply_patch(FILES, make_diff("README.md", "# Demo\n", "def broken(:\n"))
    assert patched["README.md"] == b"def broken(:\n"


def test_apply_rejects_a_patch_that_changes_nothing():
    diff = hand("calc.py", "@@ -1 +1 @@\n-def add(a, b):\n+def add(a, b):\n")
    assert rejection(FILES, diff).reason == "empty_patch"


def test_apply_rejects_a_deletion_that_leaves_content():
    diff = "--- a/d.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n"
    assert rejection({"d.txt": b"a\nb\n"}, diff).reason == "context_mismatch"


def test_apply_enforces_its_limits():
    two = FIX + make_diff("new.py", None, "X = 1\n")
    assert rejection(FILES, two, max_changed_files=1).reason == "too_large"
    assert rejection(FILES, FIX, max_file_bytes=10).reason == "too_large"
    assert rejection(FILES, "x" * (MAX_PATCH_BYTES + 1)).reason == "too_large"


def test_a_patch_is_applied_completely_or_not_at_all():
    before = dict(FILES)
    diff = make_diff("README.md", "# Demo\n", "# Changed\n") + make_diff("nope.py", "a\n", "b\n")
    assert rejection(FILES, diff).reason == "missing_file"
    assert FILES == before


# --- the patched copy ------------------------------------------------------


def tar_with(member: tarfile.TarInfo, content: bytes = b"") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        member.size = len(content)
        archive.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


def symlink_archive() -> bytes:
    member = tarfile.TarInfo("link")
    member.type = tarfile.SYMTYPE
    member.linkname = "/etc/passwd"
    return tar_with(member)


def directory_archive() -> bytes:
    member = tarfile.TarInfo("pkg")
    member.type = tarfile.DIRTYPE
    return tar_with(member)


def test_archive_depends_only_on_the_files():
    archive = build_copy_archive(FILES)
    assert archive == build_copy_archive(dict(reversed(list(FILES.items()))))
    assert read_copy_archive(archive) == FILES


def test_archive_of_no_files_round_trips():
    assert read_copy_archive(build_copy_archive({})) == {}


def test_archive_refuses_unsafe_paths():
    with pytest.raises(ValueError):
        build_copy_archive({"../x": b""})


@pytest.mark.parametrize(
    "archive",
    [
        b"not a tar archive",
        b"",
        symlink_archive(),
        directory_archive(),
        tar_with(tarfile.TarInfo("../evil.py"), b"x"),
        tar_with(tarfile.TarInfo(".git/config"), b"x"),
    ],
)
def test_reading_a_copy_refuses_anything_but_safe_regular_files(archive, tmp_path):
    with pytest.raises(ValueError):
        read_copy_archive(archive)
    with pytest.raises(ValueError):
        extract_copy(archive, tmp_path / "copy")
    assert list(tmp_path.iterdir()) == []


def test_reading_a_copy_needs_bytes():
    with pytest.raises(TypeError):
        read_copy_archive("text")


def test_extract_writes_the_copy(tmp_path):
    files = {**FILES, "pkg/deep/mod.py": b"X = 1\n"}
    copy = extract_copy(build_copy_archive(files), tmp_path / "work" / "copy")
    assert copy == tmp_path / "work" / "copy"
    assert snapshot(copy) == files
    assert [item.name for item in (tmp_path / "work").iterdir()] == ["copy"]


def test_extract_never_writes_into_an_existing_directory(tmp_path):
    target = tmp_path / "copy"
    target.mkdir()
    (target / "keep.txt").write_text("keep")
    with pytest.raises(FileExistsError):
        extract_copy(build_copy_archive(FILES), target)
    assert snapshot(target) == {"keep.txt": b"keep"}


def test_extract_rolls_back_when_writing_fails(tmp_path, monkeypatch):
    original = Path.write_bytes

    def failing(self, data):
        if self.name == "calc.py":
            raise OSError("disk full")
        return original(self, data)

    monkeypatch.setattr(Path, "write_bytes", failing)
    with pytest.raises(OSError):
        extract_copy(build_copy_archive(FILES), tmp_path / "copy")
    assert list(tmp_path.iterdir()) == []


def test_extract_replaces_what_an_interrupted_run_left(tmp_path):
    stale = tmp_path / "copy.partial"
    stale.mkdir()
    (stale / "junk.txt").write_text("junk")
    copy = extract_copy(build_copy_archive(FILES), tmp_path / "copy")
    assert snapshot(copy) == FILES
    assert not stale.exists()


@pytest.mark.skipif(os.name != "posix", reason="needs POSIX file modes")
def test_executable_files_stay_executable(tmp_path):
    files = {**FILES, "run.sh": b"#!/bin/sh\n"}
    root, git = make_repo(tmp_path, files)
    (root / "run.sh").chmod(0o755)
    (root / "calc.py").chmod(0o644)
    _, archive = apply_to_clean_copy(inspect_repository(root, git_runner=git), FIX)
    copy = extract_copy(archive, tmp_path / "copy")
    assert os.access(copy / "run.sh", os.X_OK)
    assert not os.access(copy / "calc.py", os.X_OK)


# --- applying to an inspected checkout -------------------------------------


def test_clean_copy_is_patched_and_the_checkout_is_not(tmp_path):
    root, git = make_repo(tmp_path)
    application, archive = apply_to_clean_copy(inspect_repository(root, git_runner=git), FIX)
    assert application.status == "applied"
    assert application.reason == ""
    assert application.repository_head == HEAD
    assert application.patch_sha256 == sha(FIX.encode())
    assert application.copy_sha256 == sha(archive)
    assert application.copy_files == 2
    assert application.repository_dirty is False
    assert read_copy_archive(archive) == {"calc.py": FIXED.encode(), "README.md": b"# Demo\n"}
    assert snapshot(root) == FILES


def test_clean_copy_reports_a_rejected_patch(tmp_path):
    root, git = make_repo(tmp_path)
    diff = make_diff("nope.py", "a\n", "b\n")
    application, archive = apply_to_clean_copy(inspect_repository(root, git_runner=git), diff)
    assert archive is None
    assert (application.status, application.reason) == ("rejected", "missing_file")
    assert application.changes == ()
    assert application.copy_sha256 is None
    assert "nope.py" in application.detail
    assert snapshot(root) == FILES


def test_clean_copy_records_a_dirty_checkout(tmp_path):
    root, git = make_repo(tmp_path, status=" M calc.py\n")
    application, _ = apply_to_clean_copy(inspect_repository(root, git_runner=git), FIX)
    assert application.repository_dirty is True


def test_clean_copy_refuses_a_checkout_that_changed_after_the_inspection(tmp_path):
    root, git = make_repo(tmp_path)
    inspection = inspect_repository(root, git_runner=git)
    (root / "calc.py").write_text("x = 1\n")
    with pytest.raises(PermanentStageError):
        apply_to_clean_copy(inspection, FIX)
    (root / "calc.py").unlink()
    with pytest.raises(PermanentStageError):
        apply_to_clean_copy(inspection, FIX)


def test_clean_copy_checks_its_arguments(tmp_path):
    root, git = make_repo(tmp_path)
    with pytest.raises(TypeError):
        apply_to_clean_copy(inspect_repository(root, git_runner=git), b"diff")
    with pytest.raises(TypeError):
        apply_to_clean_copy({"root": str(root)}, FIX)


# --- artefact formats ------------------------------------------------------


@pytest.mark.parametrize("application", [APPLIED, REJECTED])
def test_application_round_trips(application):
    content = encode_application(application)
    assert decode_application(content) == application
    document = json.loads(content)
    assert document["schema_version"] == APPLICATION_SCHEMA_VERSION == 1
    assert content == json.dumps(document, sort_keys=True, indent=2).encode("utf-8")


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(status="weird"),
        lambda d: d.update(reason="missing_file"),
        lambda d: d.update(copy_sha256=None),
        lambda d: d.update(status="rejected", reason=""),
        lambda d: d.update(status="rejected", reason="missing_file", changes=[]),
        lambda d: d.update(status="rejected", reason="missing_file", copy_sha256=None),
        lambda d: d.update(changes={}),
        lambda d: d.update(changes=["x"]),
        lambda d: d["changes"][0].update(path="../x"),
        lambda d: d["changes"][0].update(action="moved"),
        lambda d: d["changes"][0].update(added=-1),
        lambda d: d["changes"][0].update(hunks=True),
        lambda d: d["changes"][0].update(sha256_after=""),
        lambda d: d["changes"][0].pop("offset"),
        lambda d: d.update(copy_files=-1),
        lambda d: d.update(repository_dirty="no"),
        lambda d: d.pop("repository_head"),
        lambda d: d.pop("status"),
        lambda d: d.update(patch_sha256=""),
        lambda d: d.update(detail=5),
        lambda d: d.update(schema_version=2),
    ],
)
def test_decode_application_rejects_malformed_documents(change):
    document = json.loads(encode_application(APPLIED))
    change(document)
    with pytest.raises(PermanentStageError):
        decode_application(json.dumps(document).encode("utf-8"))


@pytest.mark.parametrize("content", [b"not json", b"[]", b"\xff", b"null"])
def test_decoders_reject_documents_that_are_not_json_objects(content):
    with pytest.raises(PermanentStageError):
        decode_application(content)
    with pytest.raises(PermanentStageError):
        decode_candidate_patch(content)


def test_encoders_and_decoders_check_their_argument_types():
    with pytest.raises(TypeError):
        encode_application({"status": "applied"})
    with pytest.raises(TypeError):
        encode_candidate_patch(FIX)
    with pytest.raises(TypeError):
        decode_application("text")
    with pytest.raises(TypeError):
        decode_candidate_patch("text")


@pytest.mark.parametrize("head", [HEAD, None])
def test_candidate_patch_round_trips(head):
    patch = CandidatePatch(FIX, head)
    assert decode_candidate_patch(encode_candidate_patch(patch)) == patch


def test_candidate_patch_validates_its_fields():
    with pytest.raises(ValueError):
        CandidatePatch(b"diff")
    with pytest.raises(ValueError):
        CandidatePatch(FIX, "")
    with pytest.raises(ValueError):
        CandidatePatch(FIX, 5)


@pytest.mark.parametrize(
    "document",
    [
        {"schema_version": 2, "diff": FIX},
        {"diff": FIX},
        {"schema_version": 1},
        {"schema_version": 1, "diff": 5},
        {"schema_version": 1, "diff": FIX, "repository_head": ""},
    ],
)
def test_decode_candidate_patch_rejects_malformed_documents(document):
    with pytest.raises(PermanentStageError):
        decode_candidate_patch(json.dumps(document).encode("utf-8"))


# --- the stage -------------------------------------------------------------


def test_stage_implements_the_stage_contract(tmp_path):
    root, git = make_repo(tmp_path)
    assert isinstance(make_stage(MemoryArtefactStore(), root, git), Stage)


def test_stage_comes_after_s15_and_feeds_s17():
    definition = build_default_pipeline_definition()
    assert set(definition.dependencies_for("S16")) == {"S15"}
    assert "S16" in definition.dependencies_for("S17")
    assert PATCH_INPUT_KEY == "S15.candidate_patch.json"


def test_stage_publishes_the_outcome_and_the_patched_copy(tmp_path):
    root, git = make_repo(tmp_path)
    store = MemoryArtefactStore()
    result = run_stage(store, root, git, FIX)
    report, copy = result.outputs
    assert (report.stage_id, report.name, report.media_type) == (
        "S16", APPLICATION_NAME, APPLICATION_MEDIA_TYPE,
    )
    assert (copy.stage_id, copy.name, copy.media_type) == ("S16", COPY_NAME, COPY_MEDIA_TYPE)
    assert (report.job_id, report.iteration, copy.iteration) == (JOB, 0, 0)
    application = outcome(store, result)
    assert application.status == "applied"
    assert application.repository_head == HEAD
    assert application.copy_sha256 == sha(store.read(copy))
    assert [(change.path, change.action) for change in application.changes] == [
        ("calc.py", "modified"),
    ]
    assert read_copy_archive(store.read(copy))["calc.py"] == FIXED.encode()
    assert snapshot(root) == FILES
    assert result.signal is None


def test_stage_stores_the_copy_before_the_outcome(tmp_path):
    root, git = make_repo(tmp_path)
    store = MemoryArtefactStore()
    run_stage(store, root, git, FIX)
    assert store.writes == [f"S15.{PATCH_NAME}", f"S16.{COPY_NAME}", f"S16.{APPLICATION_NAME}"]


@pytest.mark.parametrize(
    ("diff", "reason"),
    [
        ("", "empty_patch"),
        ("this is not a diff\n", "malformed_patch"),
        (hand("../evil.py", "@@ -1 +1 @@\n-a\n+b\n"), "unsafe_path"),
        (make_diff("nope.py", "a\n", "b\n"), "missing_file"),
        (make_diff("calc.py", None, "X = 1\n"), "file_exists"),
        (make_diff("calc.py", CALC.replace("a / b", "a - b"), FIXED), "context_mismatch"),
        (make_diff("calc.py", CALC, CALC + "def broken(:\n"), "syntax_error"),
    ],
)
def test_stage_reports_a_rejected_patch_without_a_copy(tmp_path, diff, reason):
    root, git = make_repo(tmp_path)
    store = MemoryArtefactStore()
    result = run_stage(store, root, git, diff)
    (report,) = result.outputs
    assert report.name == APPLICATION_NAME
    application = outcome(store, result)
    assert (application.status, application.reason) == ("rejected", reason)
    assert application.changes == () and application.copy_sha256 is None
    assert not any(uri.endswith(COPY_NAME) for uri in store.items)
    assert snapshot(root) == FILES


def test_stage_output_is_deterministic(tmp_path):
    root, git = make_repo(tmp_path)
    first, second = MemoryArtefactStore(), MemoryArtefactStore()
    run_stage(first, root, git, FIX)
    run_stage(second, root, git, FIX)
    assert first.items == second.items


def test_stage_keeps_the_attempts_of_the_repair_loop_apart(tmp_path):
    root, git = make_repo(tmp_path)
    store = MemoryArtefactStore()
    failed = run_stage(store, root, git, make_diff("nope.py", "a\n", "b\n"), iteration=1)
    passed = run_stage(store, root, git, FIX, iteration=2)
    assert [ref.iteration for ref in failed.outputs] == [1]
    assert [ref.iteration for ref in passed.outputs] == [2, 2]
    assert outcome(store, failed).status == "rejected"
    assert outcome(store, passed).status == "applied"


def test_stage_refuses_a_patch_written_for_another_commit(tmp_path):
    root, git = make_repo(tmp_path)
    store = MemoryArtefactStore()
    with pytest.raises(PermanentStageError):
        run_stage(store, root, git, FIX, head="f" * 40)
    assert store.writes == [f"S15.{PATCH_NAME}"]
    assert outcome(store, run_stage(store, root, git, FIX, head=None)).status == "applied"


def test_stage_needs_its_input(tmp_path):
    root, git = make_repo(tmp_path)
    store = MemoryArtefactStore()
    stage = make_stage(store, root, git)
    with pytest.raises(PermanentStageError):
        stage.run(StageContext(job_id=JOB, stage_id="S16", iteration=0, inputs={}))
    context = patch_context(store, encode_candidate_patch(CandidatePatch(FIX)))
    store.items.clear()
    with pytest.raises(PermanentStageError):
        stage.run(context)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (OSError("offline"), TransientStageError),
        (ValueError("bad reference"), PermanentStageError),
        (FileNotFoundError("gone"), PermanentStageError),
    ],
)
def test_stage_classifies_read_errors(tmp_path, error, expected):
    root, git = make_repo(tmp_path)
    store = MemoryArtefactStore()
    context = patch_context(store, encode_candidate_patch(CandidatePatch(FIX)))
    store.read_error = error
    with pytest.raises(expected):
        make_stage(store, root, git).run(context)


def test_stage_reports_a_failed_write_as_transient(tmp_path):
    root, git = make_repo(tmp_path)
    store = MemoryArtefactStore()
    context = patch_context(store, encode_candidate_patch(CandidatePatch(FIX)))
    store.write_error = OSError("disk full")
    with pytest.raises(TransientStageError):
        make_stage(store, root, git).run(context)
    assert snapshot(root) == FILES


@pytest.mark.parametrize("content", [b"not json", b"[]", b'{"schema_version": 1}'])
def test_stage_rejects_a_malformed_candidate_patch(tmp_path, content):
    root, git = make_repo(tmp_path)
    store = MemoryArtefactStore()
    with pytest.raises(PermanentStageError):
        make_stage(store, root, git).run(patch_context(store, content))


def test_stage_reads_another_patch_format_through_its_decoder(tmp_path):
    root, git = make_repo(tmp_path)
    store = MemoryArtefactStore()
    key = "S15.patch.diff"
    stage = make_stage(
        store, root, git,
        patch_input_key=key,
        patch_decoder=lambda content: CandidatePatch(content.decode("utf-8")),
    )
    result = stage.run(patch_context(store, FIX.encode(), name="patch.diff"))
    assert outcome(store, result).status == "applied"
    with pytest.raises(PermanentStageError):
        stage.run(patch_context(store, FIX.encode()))


@pytest.mark.parametrize(
    "decoder",
    [
        lambda content: FIX,
        lambda content: None,
        lambda content: {}["diff"],
        lambda content: int("x"),
    ],
)
def test_stage_does_not_trust_a_decoder(tmp_path, decoder):
    root, git = make_repo(tmp_path)
    store = MemoryArtefactStore()
    stage = make_stage(store, root, git, patch_decoder=decoder)
    with pytest.raises(PermanentStageError):
        stage.run(patch_context(store, b"anything"))


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"artefact_store": object()}, TypeError),
        ({"repository_locator": None}, TypeError),
        ({"patch_input_key": ""}, TypeError),
        ({"patch_input_key": 5}, TypeError),
        ({"patch_decoder": None}, TypeError),
        ({"git_runner": 5}, TypeError),
        ({"max_files": 0}, ValueError),
        ({"max_file_bytes": True}, ValueError),
    ],
)
def test_stage_validates_its_configuration(options, error):
    values = {"artefact_store": MemoryArtefactStore(), "repository_locator": lambda job_id: "."}
    values.update(options)
    with pytest.raises(error):
        PatchApplicationStage(**values)


def test_stage_needs_a_stage_context(tmp_path):
    root, git = make_repo(tmp_path)
    with pytest.raises(TypeError):
        make_stage(MemoryArtefactStore(), root, git).run({"job_id": JOB})


def failing_locator(job_id):
    raise RuntimeError("no such job")


@pytest.mark.parametrize("locator", [failing_locator, lambda job_id: None, lambda job_id: "  "])
def test_stage_reports_an_unknown_repository(locator):
    store = MemoryArtefactStore()
    stage = PatchApplicationStage(artefact_store=store, repository_locator=locator)
    with pytest.raises(PermanentStageError):
        stage.run(patch_context(store, encode_candidate_patch(CandidatePatch(FIX))))


def test_stage_respects_the_repository_limits(tmp_path):
    root, git = make_repo(tmp_path)
    store = MemoryArtefactStore()
    context = patch_context(store, encode_candidate_patch(CandidatePatch(FIX)))
    with pytest.raises(PermanentStageError):
        make_stage(store, root, git, max_files=1).run(context)


# --- data flow -------------------------------------------------------------


def test_stage_works_with_the_filesystem_store(tmp_path):
    root, git = make_repo(tmp_path)
    store = FilesystemArtefactStore(tmp_path / "store")
    result = run_stage(store, root, git, FIX)
    report, copy = result.outputs
    application = decode_application(store.read(report))
    assert application.copy_sha256 == sha(store.read(copy))
    assert snapshot(extract_copy(store.read(copy), tmp_path / "copy"))["calc.py"] == FIXED.encode()


def test_patched_copy_agrees_with_the_s1_manifest_and_fixes_the_defect(tmp_path):
    root, git = make_repo(tmp_path)
    store = MemoryArtefactStore()
    s1 = RepositoryPreparationStage(
        artefact_store=store, repository_locator=lambda job_id: root, git_runner=git
    )
    (manifest_ref,) = s1.run(
        StageContext(job_id=JOB, stage_id="S1", iteration=0, inputs={})
    ).outputs
    manifest = decode_manifest(store.read(manifest_ref))

    result = run_stage(store, root, git, FIX, head=manifest.head_commit)
    application = outcome(store, result)
    copy = read_copy_archive(store.read(result.outputs[1]))

    assert application.repository_head == manifest.head_commit
    listed = {item.path: item.sha256 for item in manifest.files}
    assert set(copy) == set(listed)
    (change,) = application.changes
    assert change.sha256_before == listed["calc.py"]
    assert change.sha256_after == sha(copy["calc.py"])
    assert {path for path in copy if sha(copy[path]) != listed[path]} == {"calc.py"}

    # The original code divides by zero; the patched copy refuses the input.
    original, patched = {}, {}
    exec(compile(CALC, "calc.py", "exec"), original)
    exec(compile(copy["calc.py"].decode("utf-8"), "calc.py", "exec"), patched)
    with pytest.raises(ZeroDivisionError):
        original["div"](1, 0)
    with pytest.raises(ValueError):
        patched["div"](1, 0)
    assert patched["div"](6, 3) == 2


@pytest.mark.skipif(shutil.which("git") is None, reason="needs Git")
def test_stage_applies_a_diff_written_by_git(tmp_path):
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    (root / "calc.py").write_text(CALC)
    (root / "old.txt").write_text("old\n")

    def git(*arguments: str) -> str:
        options = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        options += ["-c", "commit.gpgsign=false"]
        done = subprocess.run(
            ["git", *options, *arguments], cwd=root, check=True, capture_output=True, text=True
        )
        return done.stdout

    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "initial")
    (root / "calc.py").write_text(FIXED)
    (root / "old.txt").unlink()
    (root / "new.py").write_text("X = 1\n")
    git("add", "-A")
    diff = git("diff", "--cached")
    git("reset", "-q", "--hard")

    store = MemoryArtefactStore()
    head = git("rev-parse", "HEAD").strip()
    context = patch_context(store, encode_candidate_patch(CandidatePatch(diff, head)))
    stage = PatchApplicationStage(artefact_store=store, repository_locator=lambda job_id: root)
    result = stage.run(context)

    application = outcome(store, result)
    assert application.status == "applied"
    assert [(change.path, change.action) for change in application.changes] == [
        ("calc.py", "modified"), ("new.py", "created"), ("old.txt", "deleted"),
    ]
    assert read_copy_archive(store.read(result.outputs[1])) == {
        "calc.py": FIXED.encode(), "new.py": b"X = 1\n",
    }
    assert git("status", "--porcelain") == ""
