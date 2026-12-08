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
