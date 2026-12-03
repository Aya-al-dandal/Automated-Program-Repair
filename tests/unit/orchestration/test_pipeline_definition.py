
import pytest

from apr.orchestration.definition import (
    PipelineDefinition,
    StageDefinition,
)


def test_pipeline_definition_preserves_stage_dependencies():
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="S2"),
            StageDefinition(stage_id="S3"),
            StageDefinition(stage_id="S5"),
            StageDefinition(stage_id="S6"),
            StageDefinition(
                stage_id="S7",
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
        )
    )

    assert definition.get_stage("S8").dependencies == (
        "S2", "S3", "S5", "S6"
    )

    assert definition.get_stage("S8").optional_dependencies == ("S7",)

    assert definition.get_stage("S9").dependencies == ("S8",)

    assert definition.get_stage("S10").dependencies == ("S8", "S9")


def test_pipeline_definition_rejects_duplicate_stage_ids():
    with pytest.raises(ValueError, match="duplicate"):
        PipelineDefinition(
            stages=(
                StageDefinition(stage_id="S8"),
                StageDefinition(stage_id="S8"),
            )
        )


def test_pipeline_definition_rejects_unknown_dependencies():
    with pytest.raises(ValueError, match="unknown"):
        PipelineDefinition(
            stages=(
                StageDefinition(
                    stage_id="S9",
                    dependencies=("S8",),
                ),
            )
        )


def test_pipeline_definition_rejects_circular_dependencies():
    with pytest.raises(ValueError, match="cycle"):
        PipelineDefinition(
            stages=(
                StageDefinition(
                    stage_id="S8",
                    dependencies=("S9",),
                ),
                StageDefinition(
                    stage_id="S9",
                    dependencies=("S8",),
                ),
            )
        )


def test_optional_dependency_is_included_when_enabled():
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="S6"),
            StageDefinition(
                stage_id="S7",
                optional=True,
            ),
            StageDefinition(
                stage_id="S8",
                dependencies=("S6",),
                optional_dependencies=("S7",),
            ),
        ),
        enabled_optional_stages=("S7",),
    )

    assert definition.dependencies_for("S8") == ("S6", "S7")


def test_optional_dependency_is_ignored_when_disabled():
    definition = PipelineDefinition(
        stages=(
            StageDefinition(stage_id="S6"),
            StageDefinition(
                stage_id="S7",
                optional=True,
            ),
            StageDefinition(
                stage_id="S8",
                dependencies=("S6",),
                optional_dependencies=("S7",),
            ),
        ),
        enabled_optional_stages=(),
    )

    assert definition.dependencies_for("S8") == ("S6",)


def test_pipeline_definition_rejects_undeclared_enabled_optional_stage():
    stages = (
        StageDefinition("S6"),
        StageDefinition("S8", dependencies=("S6",)),
    )

    with pytest.raises(ValueError, match="optional"):
        PipelineDefinition(
            stages=stages,
            enabled_optional_stages=("S7",),
        )


def test_pipeline_definition_rejects_duplicate_enabled_optional_stages():
    stages = (
        StageDefinition("S6"),
        StageDefinition(
            "S7",
            optional=True,
        ),
        StageDefinition(
            "S8",
            dependencies=("S6",),
            optional_dependencies=("S7",),
        ),
    )

    with pytest.raises(ValueError, match="duplicate"):
        PipelineDefinition(
            stages=stages,
            enabled_optional_stages=("S7", "S7"),
        )


def test_pipeline_definition_rejects_invalid_enabled_optional_stages_type():
    stages = (StageDefinition("S6"),)

    with pytest.raises(TypeError):
        PipelineDefinition(
            stages=stages,
            enabled_optional_stages="S7",
        )


def test_optional_stage_is_excluded_when_disabled():
    stages = (
        StageDefinition("S6"),
        StageDefinition(
            "S7",
            dependencies=("S6",),
            optional=True,
        ),
        StageDefinition(
            "S8",
            dependencies=("S6",),
            optional_dependencies=("S7",),
        ),
    )

    definition = PipelineDefinition(
        stages=stages,
        enabled_optional_stages=(),
    )

    assert "S7" not in definition.active_stage_ids
    assert "S8" in definition.active_stage_ids


def test_optional_stage_is_included_when_enabled():
    stages = (
        StageDefinition("S6"),
        StageDefinition(
            "S7",
            dependencies=("S6",),
            optional=True,
        ),
        StageDefinition(
            "S8",
            dependencies=("S6",),
            optional_dependencies=("S7",),
        ),
    )

    definition = PipelineDefinition(
        stages=stages,
        enabled_optional_stages=("S7",),
    )

    assert "S7" in definition.active_stage_ids
    assert "S8" in definition.active_stage_ids


def test_required_stage_cannot_be_disabled():
    stages = (
        StageDefinition("S6"),
        StageDefinition("S8", dependencies=("S6",)),
    )

    with pytest.raises(ValueError, match="optional"):
        PipelineDefinition(
            stages=stages,
            enabled_optional_stages=("S6",),
        )
def test_pipeline_definition_rejects_required_dependency_on_disabled_optional_stage():
    stages = (
        StageDefinition("S6"),
        StageDefinition(
            "S7",
            dependencies=("S6",),
            optional=True,
        ),
        StageDefinition(
            "S8",
            dependencies=("S6", "S7"),
        ),
    )

    with pytest.raises(ValueError, match="disabled optional stage"):
        PipelineDefinition(
            stages=stages,
            enabled_optional_stages=(),
        )