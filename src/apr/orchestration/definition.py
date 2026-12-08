
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class StageDefinition:
    stage_id: str
    dependencies: tuple[str, ...] = ()
    optional_dependencies: tuple[str, ...] = ()
    optional: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.stage_id, str) or not self.stage_id.strip():
            raise ValueError("stage_id must be a non-empty string")

        if not isinstance(self.optional, bool):
            raise TypeError("optional must be a boolean")

        for field_name in ("dependencies", "optional_dependencies"):
            value = getattr(self, field_name)

            if not isinstance(value, (tuple, list)):
                raise TypeError(f"{field_name} must be a tuple or list")

            if any(
                not isinstance(item, str) or not item.strip()
                for item in value
            ):
                raise ValueError(
                    f"{field_name} must contain non-empty strings"
                )

            if len(value) != len(set(value)):
                raise ValueError(
                    f"{field_name} contains duplicate dependencies"
                )

            if self.stage_id in value:
                raise ValueError("A stage cannot depend on itself")

            object.__setattr__(self, field_name, tuple(value))

        overlap = set(self.dependencies) & set(self.optional_dependencies)

        if overlap:
            raise ValueError(
                "A dependency cannot be both required and optional"
            )


@dataclass(frozen=True)
class PipelineDefinition:
    stages: tuple[StageDefinition, ...]
    enabled_optional_stages: tuple[str, ...] = ()

    _stage_index: Mapping[str, StageDefinition] = field(
        init=False,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        if not isinstance(self.stages, (tuple, list)):
            raise TypeError("stages must be a tuple or list")

        stages = tuple(self.stages)

        if any(
            not isinstance(stage, StageDefinition)
            for stage in stages
        ):
            raise TypeError(
                "All stages must be StageDefinition instances"
            )

        object.__setattr__(self, "stages", stages)

        stage_index = {}

        for stage in stages:
            if stage.stage_id in stage_index:
                raise ValueError(
                    f"duplicate stage ID: {stage.stage_id}"
                )

            stage_index[stage.stage_id] = stage

        object.__setattr__(
            self,
            "_stage_index",
            MappingProxyType(stage_index),
        )

        # Validate that all dependencies refer to known stages.
        for stage in stages:
            all_dependencies = (
                stage.dependencies + stage.optional_dependencies
            )

            for dependency in all_dependencies:
                if dependency not in stage_index:
                    raise ValueError(
                        f"unknown dependency: {dependency}"
                    )

        # Validate the complete dependency graph, including
        # optional dependencies.
        self._validate_acyclic_graph()

        # Validate enabled optional stages.
        enabled = self.enabled_optional_stages

        if not isinstance(enabled, (tuple, list)):
            raise TypeError(
                "enabled_optional_stages must be a tuple or list"
            )

        enabled = tuple(enabled)

        if any(
            not isinstance(item, str) or not item.strip()
            for item in enabled
        ):
            raise ValueError(
                "enabled_optional_stages must contain non-empty strings"
            )

        if len(enabled) != len(set(enabled)):
            raise ValueError(
                "duplicate enabled optional stage IDs"
            )

        for stage_id in enabled:
            stage = stage_index.get(stage_id)

            if stage is None or not stage.optional:
                raise ValueError(
                    f"Stage {stage_id} is not a declared optional stage"
                )

        object.__setattr__(
            self,
            "enabled_optional_stages",
            enabled,
        )

        # Validate dependencies of active stages.
        self._validate_active_dependencies()

    def _validate_acyclic_graph(self) -> None:
        visited = set()
        visiting = set()

        def visit(stage_id: str) -> None:
            if stage_id in visiting:
                raise ValueError(
                    "Pipeline contains a dependency cycle"
                )

            if stage_id in visited:
                return

            visiting.add(stage_id)

            stage = self._stage_index[stage_id]

            all_dependencies = (
                stage.dependencies + stage.optional_dependencies
            )

            for dependency in all_dependencies:
                visit(dependency)

            visiting.remove(stage_id)
            visited.add(stage_id)

        for stage_id in self._stage_index:
            visit(stage_id)

    @property
    def active_stage_ids(self) -> tuple[str, ...]:
        enabled = set(self.enabled_optional_stages)

        return tuple(
            stage.stage_id
            for stage in self.stages
            if not stage.optional or stage.stage_id in enabled
        )

    @property
    def execution_order(self) -> tuple[str, ...]:
        active = self.active_stage_ids

        remaining = {
            stage_id: set(self.dependencies_for(stage_id))
            for stage_id in active
        }
        ready = [
            stage_id for stage_id in active if not remaining[stage_id]
        ]
        order = []

        while ready:
            stage_id = min(ready, key=active.index)
            ready.remove(stage_id)
            order.append(stage_id)

            for other in active:
                if stage_id in remaining[other]:
                    remaining[other].remove(stage_id)

                    if not remaining[other]:
                        ready.append(other)

        return tuple(order)

    def _validate_active_dependencies(self) -> None:
        active = set(self.active_stage_ids)

        for stage_id in active:
            stage = self._stage_index[stage_id]

            for dependency in stage.dependencies:
                if dependency not in active:
                    raise ValueError(
                        f"Active stage {stage_id} depends on disabled "
                        f"optional stage {dependency}"
                    )

    def get_stage(self, stage_id: str) -> StageDefinition:
        try:
            return self._stage_index[stage_id]
        except KeyError:
            raise KeyError(
                f"Unknown stage ID: {stage_id}"
            ) from None

    def dependencies_for(self, stage_id: str) -> tuple[str, ...]:
        stage = self.get_stage(stage_id)

        if stage_id not in self.active_stage_ids:
            raise ValueError(
                f"Stage {stage_id} is not active"
            )

        enabled = set(self.enabled_optional_stages)

        active_optional_dependencies = tuple(
            dependency
            for dependency in stage.optional_dependencies
            if dependency in enabled
        )

        return stage.dependencies + active_optional_dependencies
