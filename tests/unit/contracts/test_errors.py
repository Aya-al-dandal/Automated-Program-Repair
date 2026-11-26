"""Tests for apr.contracts.errors."""

import json

import pytest

from apr.contracts.errors import (
    PermanentStageError,
    StageError,
    TransientStageError,
)


def test_both_errors_are_stage_errors():
    assert issubclass(TransientStageError, StageError)
    assert issubclass(PermanentStageError, StageError)


def test_transient_and_permanent_are_different_types():
    assert not issubclass(TransientStageError, PermanentStageError)
    assert not issubclass(PermanentStageError, TransientStageError)


def test_message_is_kept_and_printed():
    error = TransientStageError("LLM timeout")

    assert error.message == "LLM timeout"
    assert str(error) == "LLM timeout"


def test_kind_of_each_error():
    assert TransientStageError("x").kind == "transient"
    assert PermanentStageError("x").kind == "permanent"


def test_to_dict_is_json_friendly():
    error = PermanentStageError("repository not found")

    data = error.to_dict()

    assert data == {
        "type": "PermanentStageError",
        "kind": "permanent",
        "message": "repository not found",
    }

    json.dumps(data)


def test_errors_can_be_raised_and_caught_as_the_base_class():
    with pytest.raises(StageError):
        raise TransientStageError("rate limit")


def test_original_cause_is_preserved_when_chained():
    try:
        try:
            raise TimeoutError("socket timed out")
        except TimeoutError as original_error:
            raise TransientStageError("LLM call failed") from original_error

    except TransientStageError as error:
        assert isinstance(error.__cause__, TimeoutError)
