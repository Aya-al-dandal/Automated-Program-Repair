import pytest

from apr.orchestration.default_pipeline import (
    build_default_pipeline_definition,
)
from apr.orchestration.definition import (
    PipelineDefinition,
    StageDefinition,
)


def test_execution_order_places_dependencies_before_dependents():
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="C", dependencies=("A", "B")),
            StageDefinition(stage_id="B", dependencies=("A",)),
            StageDefinition(stage_id="A"),
        ),
    )

    order = definition.execution_order

    assert sorted(order) == ["A", "B", "C"]
    for stage_id in order:
        for dependency in definition.dependencies_for(stage_id):
            assert order.index(dependency) < order.index(stage_id)


def test_execution_order_breaks_ties_by_definition_order():
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="X", dependencies=("A",)),
            StageDefinition(stage_id="A"),
            StageDefinition(stage_id="B"),
        ),
    )

    assert definition.execution_order == ("A", "X", "B")


def _definition_with_optional_stage(enabled):
    return PipelineDefinition(
        stages=(
            StageDefinition(stage_id="S2"),
            StageDefinition(stage_id="S6"),
            StageDefinition(stage_id="S7", dependencies=("S2",), optional=True),
            StageDefinition(
                stage_id="S8",
                dependencies=("S2", "S6"),
                optional_dependencies=("S7",),
            ),
        ),
        enabled_optional_stages=enabled,
    )


def test_disabled_optional_stage_is_absent_from_execution_order():
    definition = _definition_with_optional_stage(enabled=())

    assert "S7" not in definition.active_stage_ids
    assert "S7" not in definition.execution_order
    assert "S7" not in definition.dependencies_for("S8")
    assert set(definition.execution_order) == {"S2", "S6", "S8"}


def test_enabled_optional_stage_runs_before_its_dependent():
    definition = _definition_with_optional_stage(enabled=("S7",))
    order = definition.execution_order

    assert "S7" in definition.dependencies_for("S8")
    assert set(order) == {"S2", "S6", "S7", "S8"}
    assert order.index("S7") < order.index("S8")
    assert order.index("S2") < order.index("S7")


@pytest.mark.parametrize("enabled", [(), ("S7",)])
def test_default_pipeline_execution_order_matches_active_stages(enabled):
    definition = build_default_pipeline_definition(
        enabled_optional_stages=enabled
    )
    order = definition.execution_order

    assert len(order) == len(definition.active_stage_ids)
    assert set(order) == set(definition.active_stage_ids)
    assert len(order) == len(set(order))

    for stage_id in order:
        for dependency in definition.dependencies_for(stage_id):
            assert order.index(dependency) < order.index(stage_id)
