"""Tests for stage S1 (repository preparation) and its manifest."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Sequence

import pytest

from apr.contracts.artefacts import ArtefactRef
from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.contracts.stages import Cost, Stage, StageContext, StageResult
from apr.infrastructure.filesystem_artefact_store import FilesystemArtefactStore
from apr.repository import intake
from apr.repository.intake import (
    RepositoryFile,
    RepositoryInspection,
    inspect_repository,
)
from apr.repository.structure import analyze_repository_structure
from apr.stages.s1_repository_preparation import (
    MANIFEST_MEDIA_TYPE,
    MANIFEST_NAME,
    MANIFEST_SCHEMA_VERSION,
    RepositoryPreparationStage,
    decode_manifest,
    encode_manifest,
)

HEAD = "b" * 40
JOB = "job-1"
PKG_SOURCE = "def answer():\n    return 42\n"


class FakeGit:
    def __init__(self, *, paths: str = "pkg.py\0README.md\0", dirty: str = ""):
        self.paths, self.dirty = paths, dirty

    def __call__(
        self, arguments: Sequence[str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        if command == ("rev-parse", "--show-toplevel"):
            output = str(cwd)
        elif command == ("rev-parse", "--verify", "HEAD"):
            output = HEAD
        elif command == ("status", "--porcelain=v1", "--untracked-files=all"):
            output = self.dirty
        elif command == (
            "ls-files", "--cached", "--others", "--exclude-standard", "-z"
        ):
            output = self.paths
        else:
            raise AssertionError(f"Unexpected git command: {command}")
        return subprocess.CompletedProcess(command, 0, output, "")


class MemoryArtefactStore:
    """In-memory ArtefactStore used only by these tests."""

    def __init__(self, error: Exception | None = None) -> None:
        self.items: dict[str, bytes] = {}
        self.error = error

    def write(self, *, job_id, stage_id, name, iteration, content, media_type):
        if self.error is not None:
            raise self.error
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


def make_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "pkg.py").write_text(PKG_SOURCE, encoding="utf-8")
    (root / "README.md").write_text("sample\n", encoding="utf-8")
    return root


def make_stage(root, store, *, git_runner=None, **options):
    return RepositoryPreparationStage(
        artefact_store=store,
        repository_locator=lambda job_id: root,
        git_runner=git_runner or FakeGit(),
        **options,
    )


def make_context(iteration: int = 0) -> StageContext:
    return StageContext(job_id=JOB, stage_id="S1", iteration=iteration)


# --- the stage contract -------------------------------------------------


def test_stage_implements_the_stage_protocol(tmp_path: Path) -> None:
    stage = make_stage(make_repo(tmp_path), MemoryArtefactStore())
    assert isinstance(stage, Stage)


def test_run_publishes_one_manifest_artefact(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    result = make_stage(make_repo(tmp_path), store).run(make_context())

    assert isinstance(result, StageResult)
    assert result.signal is None
    assert result.cost == Cost()
    assert len(result.outputs) == 1

    ref = result.outputs[0]
    assert (ref.job_id, ref.stage_id, ref.name, ref.iteration) == (
        JOB, "S1", MANIFEST_NAME, 0,
    )
    assert ref.media_type == MANIFEST_MEDIA_TYPE


def test_manifest_content(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    store = MemoryArtefactStore()
    result = make_stage(
        root, store, git_runner=FakeGit(dirty=" M pkg.py\n")
    ).run(make_context())

    document = json.loads(store.read(result.outputs[0]))

    assert document["schema_version"] == MANIFEST_SCHEMA_VERSION
    assert document["root"] == str(root.resolve())
    assert document["head_commit"] == HEAD
    assert document["is_dirty"] is True
    assert document["file_count"] == 2
    assert document["python_file_count"] == 1
    assert document["total_size_bytes"] == len(PKG_SOURCE) + len("sample\n")
    assert [item["path"] for item in document["files"]] == ["README.md", "pkg.py"]
    assert document["files"][1]["sha256"] == hashlib.sha256(
        PKG_SOURCE.encode("utf-8")
    ).hexdigest()


def test_running_twice_gives_identical_manifest(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    store = MemoryArtefactStore()
    stage = make_stage(root, store)

    first = stage.run(make_context())
    first_bytes = store.read(first.outputs[0])
    second = stage.run(make_context())

    assert second.outputs == first.outputs
    assert store.read(second.outputs[0]) == first_bytes


def test_iteration_of_the_context_is_used(tmp_path: Path) -> None:
    result = make_stage(make_repo(tmp_path), MemoryArtefactStore()).run(
        make_context(iteration=2)
    )
    assert result.outputs[0].iteration == 2


def test_locator_receives_the_job_id(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    seen: list[str] = []

    def locator(job_id: str) -> Path:
        seen.append(job_id)
        return root

    RepositoryPreparationStage(
        artefact_store=MemoryArtefactStore(),
        repository_locator=locator,
        git_runner=FakeGit(),
    ).run(make_context())

    assert seen == [JOB]


def test_works_with_the_filesystem_artefact_store(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    store = FilesystemArtefactStore(tmp_path / "artefacts")

    result = make_stage(root, store).run(make_context())
    inspection = decode_manifest(store.read(result.outputs[0]))

    assert inspection.head_commit == HEAD
    assert inspection.file_count == 2


# --- compatibility with S2 ----------------------------------------------


def test_manifest_is_a_valid_input_for_s2(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    ref = make_stage(make_repo(tmp_path), store).run(make_context()).outputs[0]

    key = f"{ref.stage_id}.{ref.name}"
    assert key == "S1.repository_manifest.json"

    s2_context = StageContext(
        job_id=JOB, stage_id="S2", iteration=0, inputs={key: ref}
    )
    inspection = decode_manifest(store.read(s2_context.inputs[key]))
    structure = analyze_repository_structure(inspection)

    assert structure.head_commit == HEAD
    assert structure.modules == ("pkg.py",)
    assert [item.qualified_name for item in structure.symbols] == ["answer"]
    assert structure.parse_failures == ()


def test_manifest_round_trip_keeps_the_inspection(tmp_path: Path) -> None:
    inspection = inspect_repository(make_repo(tmp_path), git_runner=FakeGit())
    assert decode_manifest(encode_manifest(inspection)) == inspection


# --- failures -----------------------------------------------------------


def test_missing_repository_is_permanent_and_writes_nothing(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    stage = make_stage(tmp_path / "missing", store)

    with pytest.raises(PermanentStageError, match="does not exist"):
        stage.run(make_context())

    assert store.items == {}


def test_locator_failure_is_permanent(tmp_path: Path) -> None:
    def locator(job_id: str) -> Path:
        raise KeyError(job_id)

    stage = RepositoryPreparationStage(
        artefact_store=MemoryArtefactStore(), repository_locator=locator
    )
    with pytest.raises(PermanentStageError, match="Could not locate"):
        stage.run(make_context())


def test_locator_stage_error_is_not_converted(tmp_path: Path) -> None:
    def locator(job_id: str) -> Path:
        raise TransientStageError("checkout is still being prepared")

    stage = RepositoryPreparationStage(
        artefact_store=MemoryArtefactStore(), repository_locator=locator
    )
    with pytest.raises(TransientStageError, match="still being prepared"):
        stage.run(make_context())


@pytest.mark.parametrize("location", [None, "", "   ", 7])
def test_unknown_location_is_permanent(location: object) -> None:
    stage = RepositoryPreparationStage(
        artefact_store=MemoryArtefactStore(),
        repository_locator=lambda job_id: location,
    )
    with pytest.raises(PermanentStageError, match="No repository location"):
        stage.run(make_context())


def test_git_timeout_is_transient(tmp_path: Path) -> None:
    def runner(arguments: Sequence[str], cwd: Path):
        raise subprocess.TimeoutExpired("git", 60)

    stage = make_stage(make_repo(tmp_path), MemoryArtefactStore(), git_runner=runner)
    with pytest.raises(TransientStageError, match="timed out"):
        stage.run(make_context())


def test_store_failure_is_transient(tmp_path: Path) -> None:
    store = MemoryArtefactStore(error=OSError("disk is busy"))
    with pytest.raises(TransientStageError, match="Could not store"):
        make_stage(make_repo(tmp_path), store).run(make_context())


def test_limits_are_applied(tmp_path: Path) -> None:
    stage = make_stage(make_repo(tmp_path), MemoryArtefactStore(), max_files=1)
    with pytest.raises(PermanentStageError, match="limit"):
        stage.run(make_context())


def test_run_rejects_a_non_context(tmp_path: Path) -> None:
    stage = make_stage(make_repo(tmp_path), MemoryArtefactStore())
    with pytest.raises(TypeError, match="StageContext"):
        stage.run({"job_id": JOB})


# --- constructor validation ---------------------------------------------


def test_constructor_rejects_a_bad_store() -> None:
    with pytest.raises(TypeError, match="ArtefactStore"):
        RepositoryPreparationStage(
            artefact_store=object(), repository_locator=lambda job_id: "."
        )


def test_constructor_rejects_a_bad_locator() -> None:
    with pytest.raises(TypeError, match="repository_locator"):
        RepositoryPreparationStage(
            artefact_store=MemoryArtefactStore(), repository_locator="repo"
        )


def test_constructor_rejects_a_bad_git_runner() -> None:
    with pytest.raises(TypeError, match="git_runner"):
        RepositoryPreparationStage(
            artefact_store=MemoryArtefactStore(),
            repository_locator=lambda job_id: ".",
            git_runner="git",
        )


@pytest.mark.parametrize("name", ["max_files", "max_file_bytes"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "10"])
def test_constructor_rejects_bad_limits(name: str, value: object) -> None:
    with pytest.raises(ValueError, match=name):
        RepositoryPreparationStage(
            artefact_store=MemoryArtefactStore(),
            repository_locator=lambda job_id: ".",
            **{name: value},
        )


# --- manifest decoding --------------------------------------------------


def _valid_document() -> dict:
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "root": "/repo",
        "head_commit": HEAD,
        "is_dirty": False,
        "files": [{"path": "pkg.py", "size_bytes": 3, "sha256": "ab"}],
    }


def test_decode_accepts_a_valid_document() -> None:
    inspection = decode_manifest(json.dumps(_valid_document()).encode("utf-8"))
    assert inspection == RepositoryInspection(
        root="/repo",
        head_commit=HEAD,
        is_dirty=False,
        files=(RepositoryFile(path="pkg.py", size_bytes=3, sha256="ab"),),
    )


@pytest.mark.parametrize(
    "content",
    [b"not json", b"\xff\xfe", b"[]", b"null"],
)
def test_decode_rejects_content_that_is_not_a_json_object(content: bytes) -> None:
    with pytest.raises(PermanentStageError):
        decode_manifest(content)


def test_decode_rejects_an_unknown_schema_version() -> None:
    document = {**_valid_document(), "schema_version": 99}
    with pytest.raises(PermanentStageError, match="schema version"):
        decode_manifest(json.dumps(document).encode("utf-8"))


@pytest.mark.parametrize(
    "change",
    [
        {"root": ""},
        {"head_commit": 5},
        {"is_dirty": "no"},
        {"files": "pkg.py"},
        {"files": ["pkg.py"]},
        {"files": [{"path": "pkg.py", "size_bytes": -1, "sha256": "ab"}]},
        {"files": [{"path": "pkg.py", "size_bytes": True, "sha256": "ab"}]},
        {"files": [{"path": "", "size_bytes": 1, "sha256": "ab"}]},
        {"files": [{"path": "pkg.py", "size_bytes": 1}]},
    ],
)
def test_decode_rejects_a_malformed_document(change: dict) -> None:
    document = {**_valid_document(), **change}
    with pytest.raises(PermanentStageError, match="malformed"):
        decode_manifest(json.dumps(document).encode("utf-8"))


def test_decode_rejects_a_missing_field() -> None:
    document = _valid_document()
    del document["head_commit"]
    with pytest.raises(PermanentStageError, match="malformed"):
        decode_manifest(json.dumps(document).encode("utf-8"))


def test_decode_rejects_non_bytes() -> None:
    with pytest.raises(TypeError, match="bytes"):
        decode_manifest("{}")


def test_encode_rejects_a_non_inspection() -> None:
    with pytest.raises(TypeError, match="RepositoryInspection"):
        encode_manifest({"root": "/repo"})


# --- intake hardening ---------------------------------------------------


def test_deleted_tracked_file_is_left_out(tmp_path: Path) -> None:
    root = make_repo(tmp_path)
    runner = FakeGit(paths="pkg.py\0gone.py\0", dirty=" D gone.py\n")

    inspection = inspect_repository(root, git_runner=runner)

    assert [item.path for item in inspection.files] == ["pkg.py"]
    assert inspection.is_dirty is True


def test_default_git_runner_is_hardened(monkeypatch, tmp_path: Path) -> None:
    seen: dict = {}

    def fake_run(command, **options):
        seen["command"] = command
        seen["options"] = options
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(intake.subprocess, "run", fake_run)
    intake._default_git_runner(["status"], tmp_path)

    assert seen["command"] == ["git", "-c", "core.fsmonitor=false", "status"]
    assert seen["options"]["timeout"] == intake.GIT_TIMEOUT_SECONDS
    assert seen["options"]["env"]["GIT_OPTIONAL_LOCKS"] == "0"
    assert seen["options"]["cwd"] == tmp_path


# --- a real Git checkout ------------------------------------------------


def _git(root: Path, *arguments: str) -> None:
    subprocess.run(
        [
            "git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
            "-c", "commit.gpgsign=false", *arguments,
        ],
        cwd=root, check=True, capture_output=True,
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_real_git_checkout_end_to_end(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "pkg.py").write_text(PKG_SOURCE, encoding="utf-8")
    (root / "README.md").write_text("sample\n", encoding="utf-8")
    (root / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    (root / "ignored.log").write_text("noise\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "initial")

    store = FilesystemArtefactStore(tmp_path / "artefacts")
    stage = RepositoryPreparationStage(
        artefact_store=store, repository_locator=lambda job_id: root
    )
    inspection = decode_manifest(store.read(stage.run(make_context()).outputs[0]))

    assert len(inspection.head_commit) == 40
    assert inspection.is_dirty is False
    assert [item.path for item in inspection.files] == [
        ".gitignore", "README.md", "pkg.py",
    ]
    assert analyze_repository_structure(inspection).modules == ("pkg.py",)

    (root / "README.md").unlink()
    (root / "new.py").write_text("x = 1\n", encoding="utf-8")
    changed = inspect_repository(root)

    assert changed.is_dirty is True
    assert changed.head_commit == inspection.head_commit
    assert [item.path for item in changed.files] == [
        ".gitignore", "new.py", "pkg.py",
    ]
