"""Tests for stage S2 (repository structure) and its artefact."""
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
from apr.repository.structure import (
    ImportReference,
    RepositoryStructure,
    analyze_repository_structure,
)
from apr.stages.s1_repository_preparation import (
    RepositoryPreparationStage,
    decode_manifest,
)
from apr.stages.s2_repository_structure import (
    MANIFEST_INPUT_KEY,
    STRUCTURE_MEDIA_TYPE,
    STRUCTURE_NAME,
    STRUCTURE_SCHEMA_VERSION,
    RepositoryStructureStage,
    decode_structure,
    encode_structure,
)

HEAD = "c" * 40
JOB = "job-1"
SOURCE = (
    "import os\n"
    "from pathlib import Path\n"
    "\n"
    "@register(1)\n"
    "def helper(value):\n"
    "    return Path(value).name\n"
    "\n"
    "class Worker:\n"
    "    def run(self, value):\n"
    "        return helper(value)\n"
)


class FakeGit:
    def __init__(self, paths: str) -> None:
        self.paths = paths

    def __call__(
        self, arguments: Sequence[str], cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        if command == ("rev-parse", "--show-toplevel"):
            output = str(cwd)
        elif command == ("rev-parse", "--verify", "HEAD"):
            output = HEAD
        elif command == ("status", "--porcelain=v1", "--untracked-files=all"):
            output = ""
        elif command == (
            "ls-files", "--cached", "--others", "--exclude-standard", "-z"
        ):
            output = self.paths
        else:
            raise AssertionError(f"Unexpected git command: {command}")
        return subprocess.CompletedProcess(command, 0, output, "")


class MemoryArtefactStore:
    """In-memory ArtefactStore used only by these tests."""

    def __init__(self) -> None:
        self.items: dict[str, bytes] = {}
        self.read_error: Exception | None = None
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
        if self.read_error is not None:
            raise self.read_error
        return self.items[ref.uri]


def prepare(tmp_path: Path, store, files: dict | None = None, iteration: int = 0):
    """Create a checkout, run S1 on it and return the S2 context."""
    files = {"module.py": SOURCE} if files is None else files
    root = tmp_path / "repo"
    root.mkdir()
    for name, content in files.items():
        data = content if isinstance(content, bytes) else content.encode("utf-8")
        (root / name).write_bytes(data)
    s1 = RepositoryPreparationStage(
        artefact_store=store,
        repository_locator=lambda job_id: root,
        git_runner=FakeGit("".join(f"{name}\0" for name in files)),
    )
    manifest = s1.run(StageContext(job_id=JOB, stage_id="S1", iteration=0)).outputs[0]
    return StageContext(
        job_id=JOB,
        stage_id="S2",
        iteration=iteration,
        inputs={MANIFEST_INPUT_KEY: manifest},
    )


def run_s2(tmp_path: Path, files: dict | None = None):
    store = MemoryArtefactStore()
    context = prepare(tmp_path, store, files)
    result = RepositoryStructureStage(artefact_store=store).run(context)
    return store, result


# --- the stage contract -------------------------------------------------


def test_stage_implements_the_stage_protocol() -> None:
    assert isinstance(RepositoryStructureStage(artefact_store=MemoryArtefactStore()), Stage)


def test_s2_depends_only_on_s1_in_the_default_pipeline() -> None:
    definition = build_default_pipeline_definition()
    assert definition.dependencies_for("S2") == ("S1",)
    assert MANIFEST_INPUT_KEY == "S1.repository_manifest.json"


def test_run_publishes_one_structure_artefact(tmp_path: Path) -> None:
    _, result = run_s2(tmp_path)

    assert isinstance(result, StageResult)
    assert result.signal is None
    assert result.cost == Cost()
    assert len(result.outputs) == 1

    ref = result.outputs[0]
    assert (ref.job_id, ref.stage_id, ref.name, ref.iteration) == (
        JOB, "S2", STRUCTURE_NAME, 0,
    )
    assert ref.media_type == STRUCTURE_MEDIA_TYPE


def test_structure_content(tmp_path: Path) -> None:
    store, result = run_s2(tmp_path)
    document = json.loads(store.read(result.outputs[0]))

    assert document["schema_version"] == STRUCTURE_SCHEMA_VERSION
    assert document["root"] == str((tmp_path / "repo").resolve())
    assert document["head_commit"] == HEAD
    assert document["modules"] == ["module.py"]
    assert document["module_count"] == 1
    assert document["symbol_count"] == 3
    assert document["import_count"] == 2
    assert document["call_count"] == 3
    assert document["parse_failure_count"] == 0
    assert [(s["qualified_name"], s["kind"]) for s in document["symbols"]] == [
        ("helper", "function"), ("Worker", "class"), ("Worker.run", "function"),
    ]
    assert document["imports"][0] == {
        "path": "module.py", "line": 1, "module": "os",
        "imported_name": None, "alias": None,
    }


def test_decorator_calls_belong_to_the_enclosing_scope(tmp_path: Path) -> None:
    store, result = run_s2(tmp_path)
    structure = decode_structure(store.read(result.outputs[0]))

    assert [(c.caller, c.callee) for c in structure.calls] == [
        ("<module>", "register"), ("helper", "Path"), ("Worker.run", "helper"),
    ]


def test_running_twice_gives_identical_output(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context = prepare(tmp_path, store)
    stage = RepositoryStructureStage(artefact_store=store)

    first = stage.run(context)
    first_bytes = store.read(first.outputs[0])
    second = stage.run(context)

    assert second.outputs == first.outputs
    assert store.read(second.outputs[0]) == first_bytes


def test_iteration_of_the_context_is_used(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context = prepare(tmp_path, store, iteration=1)
    result = RepositoryStructureStage(artefact_store=store).run(context)
    assert result.outputs[0].iteration == 1


def test_output_round_trip_matches_direct_analysis(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context = prepare(tmp_path, store)
    result = RepositoryStructureStage(artefact_store=store).run(context)

    inspection = decode_manifest(store.read(context.inputs[MANIFEST_INPUT_KEY]))
    assert decode_structure(store.read(result.outputs[0])) == (
        analyze_repository_structure(inspection)
    )


def test_filesystem_store_and_next_stage_input_key(tmp_path: Path) -> None:
    store = FilesystemArtefactStore(tmp_path / "artefacts")
    context = prepare(tmp_path, store)
    ref = RepositoryStructureStage(artefact_store=store).run(context).outputs[0]

    key = f"{ref.stage_id}.{ref.name}"
    assert key == "S2.repository_structure.json"

    next_context = StageContext(
        job_id=JOB, stage_id="S3", iteration=0, inputs={key: ref}
    )
    structure = decode_structure(store.read(next_context.inputs[key]))
    assert structure.modules == ("module.py",)


# --- malformed repository files -----------------------------------------


def test_syntax_error_is_reported_as_data(tmp_path: Path) -> None:
    store, result = run_s2(
        tmp_path,
        {"broken.py": "def unfinished(:\n", "good.py": "def ready():\n    return 1\n"},
    )
    structure = decode_structure(store.read(result.outputs[0]))

    assert structure.modules == ("good.py",)
    assert [(f.path, f.line) for f in structure.parse_failures] == [("broken.py", 1)]


@pytest.mark.parametrize(
    "content",
    [b"x = 1\x00\n", b"\xff\xfe\x00bad", b"# -*- coding: no-such-codec -*-\nx = 1\n"],
)
def test_undecodable_file_is_reported_as_data(tmp_path: Path, content: bytes) -> None:
    store, result = run_s2(tmp_path, {"odd.py": content, "good.py": "x = 1\n"})
    structure = decode_structure(store.read(result.outputs[0]))

    assert structure.modules == ("good.py",)
    assert [f.path for f in structure.parse_failures] == ["odd.py"]
    assert structure.parse_failures[0].message


def test_encoding_declaration_is_honoured(tmp_path: Path) -> None:
    source = "# -*- coding: latin-1 -*-\nname = 'é'\ndef f():\n    return name\n"
    store, result = run_s2(tmp_path, {"latin.py": source.encode("latin-1")})
    structure = decode_structure(store.read(result.outputs[0]))

    assert structure.parse_failures == ()
    assert [s.qualified_name for s in structure.symbols] == ["f"]


def test_non_python_files_are_ignored(tmp_path: Path) -> None:
    store, result = run_s2(tmp_path, {"README.md": "not Python"})
    structure = decode_structure(store.read(result.outputs[0]))
    assert structure.modules == ()
    assert structure.symbols == ()


# --- failures -----------------------------------------------------------


def test_missing_input_is_permanent() -> None:
    stage = RepositoryStructureStage(artefact_store=MemoryArtefactStore())
    context = StageContext(job_id=JOB, stage_id="S2", iteration=0)
    with pytest.raises(PermanentStageError, match="S1.repository_manifest.json"):
        stage.run(context)


def test_corrupt_manifest_is_permanent(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context = prepare(tmp_path, store)
    store.items[context.inputs[MANIFEST_INPUT_KEY].uri] = b"not json"

    with pytest.raises(PermanentStageError, match="not valid JSON"):
        RepositoryStructureStage(artefact_store=store).run(context)


def test_file_changed_after_s1_is_permanent(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context = prepare(tmp_path, store)
    (tmp_path / "repo" / "module.py").write_text("x = 2\n", encoding="utf-8")

    with pytest.raises(PermanentStageError, match="changed since"):
        RepositoryStructureStage(artefact_store=store).run(context)

    assert len(store.items) == 1


def test_file_removed_after_s1_is_permanent(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context = prepare(tmp_path, store)
    (tmp_path / "repo" / "module.py").unlink()

    with pytest.raises(PermanentStageError, match="no longer available"):
        RepositoryStructureStage(artefact_store=store).run(context)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (OSError("disk is busy"), TransientStageError),
        (FileNotFoundError("gone"), PermanentStageError),
        (ValueError("outside storage root"), PermanentStageError),
    ],
)
def test_store_read_failures(tmp_path: Path, error: Exception, expected: type) -> None:
    store = MemoryArtefactStore()
    context = prepare(tmp_path, store)
    store.read_error = error

    with pytest.raises(expected):
        RepositoryStructureStage(artefact_store=store).run(context)


def test_store_write_failure_is_transient(tmp_path: Path) -> None:
    store = MemoryArtefactStore()
    context = prepare(tmp_path, store)
    store.write_error = OSError("disk is busy")

    with pytest.raises(TransientStageError, match="Could not store"):
        RepositoryStructureStage(artefact_store=store).run(context)


def test_constructor_rejects_a_bad_store() -> None:
    with pytest.raises(TypeError, match="ArtefactStore"):
        RepositoryStructureStage(artefact_store=object())


def test_run_rejects_a_non_context() -> None:
    stage = RepositoryStructureStage(artefact_store=MemoryArtefactStore())
    with pytest.raises(TypeError, match="StageContext"):
        stage.run({"job_id": JOB})


# --- artefact decoding --------------------------------------------------


def _valid_document() -> dict:
    structure = RepositoryStructure(
        root="/repo", head_commit=HEAD, modules=("a.py",),
        symbols=(), imports=(), calls=(), parse_failures=(),
    )
    return json.loads(encode_structure(structure))


def _decode(document: object) -> RepositoryStructure:
    return decode_structure(json.dumps(document).encode("utf-8"))


def test_decode_accepts_a_valid_document() -> None:
    structure = _decode(_valid_document())
    assert structure.root == "/repo"
    assert structure.modules == ("a.py",)


def test_decode_fills_optional_import_fields() -> None:
    document = {
        **_valid_document(),
        "imports": [{"path": "a.py", "line": 1, "module": "os"}],
    }
    assert _decode(document).imports == (ImportReference("a.py", 1, "os"),)


@pytest.mark.parametrize("content", [b"not json", b"\xff\xfe", b"[]", b"null"])
def test_decode_rejects_content_that_is_not_a_json_object(content: bytes) -> None:
    with pytest.raises(PermanentStageError):
        decode_structure(content)


def test_decode_rejects_an_unknown_schema_version() -> None:
    with pytest.raises(PermanentStageError, match="schema version"):
        _decode({**_valid_document(), "schema_version": 99})


@pytest.mark.parametrize(
    "change",
    [
        {"root": ""},
        {"head_commit": None},
        {"modules": "a.py"},
        {"modules": [1]},
        {"symbols": {}},
        {"symbols": [5]},
        {"symbols": [{"path": "a.py"}]},
        {"calls": [{"path": "a.py", "line": "1", "caller": "x", "callee": "y"}]},
        {"imports": [{"path": "a.py", "line": True, "module": "os"}]},
        {"imports": [{"path": "a.py", "line": 1, "module": "os", "alias": 3}]},
        {"parse_failures": [{"path": "a.py", "line": 1, "column": 0, "message": 3}]},
    ],
)
def test_decode_rejects_a_malformed_document(change: dict) -> None:
    with pytest.raises(PermanentStageError, match="malformed"):
        _decode({**_valid_document(), **change})


def test_decode_rejects_a_missing_field() -> None:
    document = _valid_document()
    del document["calls"]
    with pytest.raises(PermanentStageError, match="malformed"):
        _decode(document)


def test_decode_rejects_non_bytes() -> None:
    with pytest.raises(TypeError, match="bytes"):
        decode_structure("{}")


def test_encode_rejects_a_non_structure() -> None:
    with pytest.raises(TypeError, match="RepositoryStructure"):
        encode_structure({"root": "/repo"})
