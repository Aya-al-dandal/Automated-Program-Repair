
import pytest

from apr.orchestration.default_pipeline import (
    build_default_pipeline_definition,
)


def test_default_pipeline_contains_all_internal_stages():
    definition = build_default_pipeline_definition()

    assert definition.active_stage_ids == (
        "S1", "S2", "S3", "S4", "S5", "S6",
        "S8", "S9", "S10", "S11", "S12", "S13",
        "S14", "S15", "S16", "S17", "S18.1",
    )


def test_default_pipeline_excludes_external_scoring_stage():
    definition = build_default_pipeline_definition()

    assert "S18.2" not in definition.active_stage_ids


def test_default_pipeline_disables_optional_history_stage_by_default():
    definition = build_default_pipeline_definition()

    assert "S7" not in definition.active_stage_ids


def test_default_pipeline_can_enable_history_stage():
    definition = build_default_pipeline_definition(
        enabled_optional_stages=("S7",)
    )

    assert "S7" in definition.active_stage_ids
    assert definition.dependencies_for("S7") == ("S2", "S6")
    assert "S7" in definition.dependencies_for("S8")


def test_default_pipeline_preserves_required_dependencies():
    definition = build_default_pipeline_definition()

    assert definition.dependencies_for("S3") == ("S1", "S2")
    assert definition.dependencies_for("S8") == ("S2", "S3", "S5", "S6")
    assert definition.dependencies_for("S10") == ("S8", "S9")
    assert definition.dependencies_for("S15") == ("S12", "S14")
    assert definition.dependencies_for("S17") == ("S4", "S14", "S16")
    assert definition.dependencies_for("S18.1") == ("S17",)
