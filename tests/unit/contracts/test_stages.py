import dataclasses

import pytest

from apr.contracts.artefacts import ArtefactRef
from apr.contracts.jobs import Verdict
from apr.contracts.signals import Signal, SignalKind
from apr.contracts.stages import Cost, Stage, StageContext, StageResult


def make_ref(**overrides):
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


def make_context(**overrides):
    values = {"job_id": "job-1", "stage_id": "S10", "iteration": 0}
    values.update(overrides)
    return StageContext(**values)


# ---- Cost ------------------------------------------------------------


def test_cost_defaults_to_zero():
    assert Cost() == Cost(tokens=0, calls=0)


def test_cost_keeps_its_values():
    cost = Cost(tokens=120, calls=3)

    assert cost.tokens == 120
    assert cost.calls == 3


def test_cost_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        Cost().tokens = 1


@pytest.mark.parametrize("field", ["tokens", "calls"])
@pytest.mark.parametrize("value", [1.5, "1", None, True, False])
def test_cost_rejects_a_value_that_is_not_an_integer(field, value):
    with pytest.raises(TypeError):
        Cost(**{field: value})


@pytest.mark.parametrize("field", ["tokens", "calls"])
def test_cost_rejects_a_negative_value(field):
    with pytest.raises(ValueError):
        Cost(**{field: -1})


def test_costs_can_be_added():
    assert Cost(tokens=10, calls=1) + Cost(tokens=5, calls=2) == Cost(
        tokens=15, calls=3
    )


def test_cost_cannot_be_added_to_something_else():
    with pytest.raises(TypeError):
        Cost() + 1


# ---- StageContext ----------------------------------------------------


def test_context_can_be_created_with_defaults():
    context = make_context()

    assert context.job_id == "job-1"
    assert context.stage_id == "S10"
    assert context.iteration == 0
    assert dict(context.inputs) == {}
    assert context.feedback is None


def test_context_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        make_context().iteration = 1


def test_context_keeps_inputs_by_stage_and_name():
    ref = make_ref()
    context = make_context(inputs={"S9.localization_results": ref})

    assert context.inputs["S9.localization_results"] == ref


def test_context_inputs_are_read_only():
    context = make_context(inputs={"S9.localization_results": make_ref()})

    with pytest.raises(TypeError):
        context.inputs["other"] = make_ref()


def test_context_copies_the_inputs_it_is_given():
    source = {"S9.localization_results": make_ref()}
    context = make_context(inputs=source)

    source["S9.extra"] = make_ref(name="extra")

    assert "S9.extra" not in context.inputs


def test_context_rejects_an_input_key_that_does_not_match_its_artefact():
    with pytest.raises(ValueError):
        make_context(inputs={"wrong.key": make_ref()})


def test_context_rejects_an_input_from_another_job():
    with pytest.raises(ValueError):
        make_context(inputs={"S9.localization_results": make_ref(job_id="job-2")})


def test_context_rejects_an_input_that_is_not_an_artefact_ref():
    with pytest.raises(TypeError):
        make_context(inputs={"S9.x": "not a ref"})


def test_context_rejects_inputs_that_are_not_a_mapping():
    with pytest.raises(TypeError):
        make_context(inputs=[make_ref()])


def test_context_rejects_a_non_string_input_key():
    with pytest.raises(TypeError):
        make_context(inputs={1: make_ref()})


@pytest.mark.parametrize("field", ["job_id", "stage_id"])
def test_context_rejects_an_empty_identifier(field):
    with pytest.raises(ValueError):
        make_context(**{field: ""})


@pytest.mark.parametrize("field", ["job_id", "stage_id"])
@pytest.mark.parametrize("value", [None, 1])
def test_context_rejects_an_identifier_that_is_not_a_string(field, value):
    with pytest.raises(TypeError):
        make_context(**{field: value})


@pytest.mark.parametrize("iteration", [1.5, "0", None, True])
def test_context_rejects_an_iteration_that_is_not_an_integer(iteration):
    with pytest.raises(TypeError):
        make_context(iteration=iteration)


def test_context_rejects_a_negative_iteration():
    with pytest.raises(ValueError):
        make_context(iteration=-1)


def test_context_accepts_a_signal_as_feedback():
    signal = Signal(kind=SignalKind.EVIDENCE_GAP, reason="missing_context")

    assert make_context(iteration=1, feedback=signal).feedback == signal


def test_context_rejects_feedback_that_is_not_a_signal():
    with pytest.raises(TypeError):
        make_context(feedback="EVIDENCE_GAP")


# ---- StageResult -----------------------------------------------------


def test_result_defaults_to_no_outputs_zero_cost_and_no_signal():
    result = StageResult()

    assert result.outputs == ()
    assert result.cost == Cost()
    assert result.signal is None


def test_result_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        StageResult().signal = None


def test_result_turns_a_list_of_outputs_into_a_tuple():
    ref = make_ref()

    assert StageResult(outputs=[ref]).outputs == (ref,)


def test_result_keeps_cost_and_signal():
    signal = Signal(kind=SignalKind.REPAIR_FAILURE, reason="tests_failed")
    result = StageResult(cost=Cost(tokens=5, calls=1), signal=signal)

    assert result.cost == Cost(tokens=5, calls=1)
    assert result.signal == signal


def test_result_has_a_verdict_that_defaults_to_none():
    assert StageResult().verdict is None
    assert StageResult(verdict=Verdict.PLAUSIBLE).verdict is Verdict.PLAUSIBLE


@pytest.mark.parametrize("verdict", ["PLAUSIBLE", 1, True, object()])
def test_result_rejects_a_verdict_that_is_not_a_verdict(verdict):
    with pytest.raises(TypeError):
        StageResult(verdict=verdict)


def test_result_rejects_outputs_that_are_not_a_tuple_or_list():
    with pytest.raises(TypeError):
        StageResult(outputs=make_ref())


def test_result_rejects_an_output_that_is_not_an_artefact_ref():
    with pytest.raises(TypeError):
        StageResult(outputs=("not a ref",))


def test_result_rejects_duplicate_output_names():
    with pytest.raises(ValueError):
        StageResult(outputs=(make_ref(), make_ref(uri="other/uri.json")))


def test_result_accepts_different_output_names():
    first = make_ref()
    second = make_ref(name="other")

    assert StageResult(outputs=(first, second)).outputs == (first, second)


def test_result_rejects_a_cost_that_is_not_a_cost():
    with pytest.raises(TypeError):
        StageResult(cost=10)


def test_result_rejects_a_signal_that_is_not_a_signal():
    with pytest.raises(TypeError):
        StageResult(signal="REPAIR_FAILURE")


# ---- Stage -----------------------------------------------------------


class _ConformingStage:
    """A minimal test-only stage that follows the interface."""

    def run(self, context):
        return StageResult()


def test_object_with_run_is_a_stage():
    assert isinstance(_ConformingStage(), Stage)


def test_object_without_run_is_not_a_stage():
    assert not isinstance(object(), Stage)


def test_stage_run_returns_a_stage_result():
    assert isinstance(_ConformingStage().run(make_context()), StageResult)
