from apr.contracts.artefact_store import ArtefactStore
from apr.contracts.artefacts import ArtefactRef


class _ConformingStore:
    """A minimal test-only store that follows the interface."""

    def __init__(self):
        self._content = {}

    def write(self, *, job_id, stage_id, name, iteration, content, media_type):
        uri = f"memory/{job_id}/{stage_id}/{iteration}/{name}"
        self._content[uri] = content
        return ArtefactRef(
            job_id=job_id,
            stage_id=stage_id,
            name=name,
            iteration=iteration,
            uri=uri,
            media_type=media_type,
        )

    def read(self, ref):
        return self._content[ref.uri]


class _MissingRead:
    def write(self, *, job_id, stage_id, name, iteration, content, media_type):
        raise NotImplementedError


def test_object_with_write_and_read_is_an_artefact_store():
    assert isinstance(_ConformingStore(), ArtefactStore)


def test_object_without_read_is_not_an_artefact_store():
    assert not isinstance(_MissingRead(), ArtefactStore)


def test_unrelated_object_is_not_an_artefact_store():
    assert not isinstance(object(), ArtefactStore)


def test_write_returns_a_reference_with_the_requested_identity():
    store = _ConformingStore()

    ref = store.write(
        job_id="job-1",
        stage_id="S9",
        name="localization_results",
        iteration=1,
        content=b"{}",
        media_type="application/json",
    )

    assert (ref.job_id, ref.stage_id, ref.name, ref.iteration) == (
        "job-1",
        "S9",
        "localization_results",
        1,
    )
    assert ref.media_type == "application/json"


def test_read_returns_what_write_stored():
    store = _ConformingStore()
    ref = store.write(
        job_id="job-1",
        stage_id="S9",
        name="notes",
        iteration=0,
        content=b"hello",
        media_type="text/plain",
    )

    assert store.read(ref) == b"hello"
