
import dataclasses

import pytest

from apr.contracts.artefacts import ArtefactRef


def make_artefact(**overrides):
    values = {
        "job_id": "job-1",
        "stage_id": "S9",
        "name": "localization_results",
        "iteration": 0,
        "uri": "artefacts/job-1/S9/localization.json",
        "media_type": "application/json",
    }
    values.update(overrides)
    return ArtefactRef(**values)


def test_artefact_ref_can_be_created():
    artefact = make_artefact()

    assert artefact.job_id == "job-1"
    assert artefact.stage_id == "S9"
    assert artefact.name == "localization_results"
    assert artefact.iteration == 0
    assert artefact.uri.endswith("localization.json")
    assert artefact.media_type == "application/json"


def test_artefact_ref_is_immutable():
    artefact = make_artefact()

    with pytest.raises(dataclasses.FrozenInstanceError):
        artefact.name = "changed"


@pytest.mark.parametrize(
    "field,value",
    [
        ("job_id", ""),
        ("stage_id", ""),
        ("name", ""),
        ("uri", ""),
        ("media_type", ""),
    ],
)
def test_artefact_ref_rejects_empty_required_strings(field, value):
    with pytest.raises(TypeError):
        make_artefact(**{field: value})


@pytest.mark.parametrize("iteration", [-1, 1.5, True])
def test_artefact_ref_rejects_invalid_iteration(iteration):
    with pytest.raises(ValueError):
        make_artefact(iteration=iteration)


def test_artefact_ref_accepts_zero_iteration():
    artefact = make_artefact(iteration=0)

    assert artefact.iteration == 0


def test_artefact_ref_accepts_positive_iteration():
    artefact = make_artefact(iteration=2)

    assert artefact.iteration == 2
