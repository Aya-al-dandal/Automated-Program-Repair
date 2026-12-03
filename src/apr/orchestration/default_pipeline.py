
from apr.orchestration.definition import (
    PipelineDefinition,
    StageDefinition,
)


def build_default_pipeline_definition(
    enabled_optional_stages: tuple[str, ...] = (),
) -> PipelineDefinition:
    """
    Build the default internal pipeline definition.

    S18.2 is intentionally excluded because external benchmark
    scoring is outside the internal pipeline.
    """

    stages = (
        StageDefinition(
            stage_id="S1",
        ),
        StageDefinition(
            stage_id="S2",
            dependencies=("S1",),
        ),
        StageDefinition(
            stage_id="S3",
            dependencies=("S1", "S2"),
        ),
        StageDefinition(
            stage_id="S4",
            dependencies=("S1",),
        ),
        StageDefinition(
            stage_id="S5",
            dependencies=("S4",),
        ),
        StageDefinition(
            stage_id="S6",
            dependencies=("S1",),
        ),
        StageDefinition(
            stage_id="S7",
            dependencies=("S2", "S6"),
            optional=True,
        ),
        StageDefinition(
            stage_id="S8",
            dependencies=("S2", "S3", "S5", "S6"),
            optional_dependencies=("S7",),
        ),
        StageDefinition(
            stage_id="S9",
            dependencies=("S8",),
        ),
        StageDefinition(
            stage_id="S10",
            dependencies=("S8", "S9"),
        ),
        StageDefinition(
            stage_id="S11",
            dependencies=("S10",),
        ),
        StageDefinition(
            stage_id="S12",
            dependencies=("S10", "S11"),
        ),
        StageDefinition(
            stage_id="S13",
            dependencies=("S12",),
        ),
        StageDefinition(
            stage_id="S14",
            dependencies=("S13",),
        ),
        StageDefinition(
            stage_id="S15",
            dependencies=("S12", "S14"),
        ),
        StageDefinition(
            stage_id="S16",
            dependencies=("S15",),
        ),
        StageDefinition(
            stage_id="S17",
            dependencies=("S4", "S14", "S16"),
        ),
        StageDefinition(
            stage_id="S18.1",
            dependencies=("S17",),
        ),
    )

    return PipelineDefinition(
        stages=stages,
        enabled_optional_stages=enabled_optional_stages,
    )
