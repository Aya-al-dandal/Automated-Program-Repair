import dataclasses

import pytest

from apr.contracts.signals import Signal, SignalKind


def test_signal_kinds_are_the_two_feedback_paths():
    assert {kind.value for kind in SignalKind} == {
        "EVIDENCE_GAP",
        "REPAIR_FAILURE",
    }


def test_signal_kind_compares_equal_to_its_text():
    assert SignalKind.EVIDENCE_GAP == "EVIDENCE_GAP"
    assert SignalKind.REPAIR_FAILURE == "REPAIR_FAILURE"


def test_signal_can_be_created():
    signal = Signal(kind=SignalKind.EVIDENCE_GAP, reason="missing_context")

    assert signal.kind is SignalKind.EVIDENCE_GAP
    assert signal.reason == "missing_context"


def test_signal_is_immutable():
    signal = Signal(kind=SignalKind.REPAIR_FAILURE, reason="tests_failed")

    with pytest.raises(dataclasses.FrozenInstanceError):
        signal.reason = "changed"


@pytest.mark.parametrize("kind", ["EVIDENCE_GAP", None, 1])
def test_signal_rejects_a_kind_that_is_not_a_signal_kind(kind):
    with pytest.raises(TypeError):
        Signal(kind=kind, reason="x")


@pytest.mark.parametrize("reason", [None, 1, b"x"])
def test_signal_rejects_a_reason_that_is_not_a_string(reason):
    with pytest.raises(TypeError):
        Signal(kind=SignalKind.EVIDENCE_GAP, reason=reason)


@pytest.mark.parametrize("reason", ["", "   ", "\t\n"])
def test_signal_rejects_a_blank_reason(reason):
    with pytest.raises(ValueError):
        Signal(kind=SignalKind.EVIDENCE_GAP, reason=reason)


def test_to_dict_returns_plain_text_values():
    signal = Signal(kind=SignalKind.REPAIR_FAILURE, reason="tests_failed")

    assert signal.to_dict() == {
        "kind": "REPAIR_FAILURE",
        "reason": "tests_failed",
    }


def test_signal_round_trips_through_a_dictionary():
    signal = Signal(kind=SignalKind.EVIDENCE_GAP, reason="missing_context")

    assert Signal.from_dict(signal.to_dict()) == signal


def test_from_dict_rejects_an_unknown_kind():
    with pytest.raises(ValueError):
        Signal.from_dict({"kind": "SOMETHING_ELSE", "reason": "x"})


def test_from_dict_rejects_data_that_is_not_a_dictionary():
    with pytest.raises(TypeError):
        Signal.from_dict(["kind", "reason"])


@pytest.mark.parametrize("missing", ["kind", "reason"])
def test_from_dict_reports_a_missing_key(missing):
    data = {"kind": "EVIDENCE_GAP", "reason": "x"}
    del data[missing]

    with pytest.raises(KeyError):
        Signal.from_dict(data)
