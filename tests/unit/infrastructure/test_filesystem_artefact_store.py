
import pytest

from apr.contracts.artefacts import ArtefactRef
from apr.infrastructure.filesystem_artefact_store import (
    FilesystemArtefactStore,
)


def test_write_stores_content_and_returns_reference(tmp_path):
    store = FilesystemArtefactStore(tmp_path)

    content = b'{"bug": "found"}'

    ref = store.write(
        job_id="job-1",
        stage_id="S9",
        name="localization_results",
        iteration=1,
        content=content,
        media_type="application/json",
    )

    assert isinstance(ref, ArtefactRef)
    assert ref.job_id == "job-1"
    assert ref.stage_id == "S9"
    assert ref.name == "localization_results"
    assert ref.iteration == 1
    assert ref.media_type == "application/json"
    assert store.read(ref) == content


def test_write_rejects_path_traversal(tmp_path):
    store = FilesystemArtefactStore(tmp_path / "artifacts")

    with pytest.raises(ValueError, match="escapes storage root"):
        store.write(
            job_id="../outside",
            stage_id="S9",
            name="result.json",
            iteration=1,
            content=b"malicious",
            media_type="application/json",
        )


def test_read_rejects_reference_outside_storage_root(tmp_path):
    store = FilesystemArtefactStore(tmp_path / "artifacts")

    outside_file = tmp_path / "outside.txt"
    outside_file.write_bytes(b"private data")

    fake_ref = ArtefactRef(
        job_id="job-1",
        stage_id="S9",
        name="outside",
        iteration=1,
        uri=str(outside_file),
        media_type="text/plain",
    )

    with pytest.raises(ValueError, match="outside storage root"):
        store.read(fake_ref)


def test_read_rejects_reference_with_mismatched_identity(tmp_path):
    store = FilesystemArtefactStore(tmp_path / "artifacts")

    ref = store.write(
        job_id="job-1",
        stage_id="S9",
        name="result_A",
        iteration=1,
        content=b"result A",
        media_type="text/plain",
    )

    forged_ref = ArtefactRef(
        job_id="job-1",
        stage_id="S10",
        name="result_B",
        iteration=1,
        uri=ref.uri,
        media_type="text/plain",
    )

    with pytest.raises(ValueError, match="does not match artefact identity"):
        store.read(forged_ref)
