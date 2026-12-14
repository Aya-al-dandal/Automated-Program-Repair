
"""Core sequential execution of the pipeline."""

from __future__ import annotations

import math
from collections.abc import Mapping

from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.contracts.stages import Stage, StageContext, StageResult
from apr.jobs.store import JobStore
from apr.orchestration.definition import PipelineDefinition


class PipelineOrchestrator:
    """Coordinates the sequential execution of pipeline stages."""

    def __init__(
        self,
        *,
        stages: Mapping[str, Stage],
        definition: PipelineDefinition,
        job_store: JobStore,
        lease_seconds: float,
        verdict_stage_id: str | None = None,
    ) -> None:
        if not isinstance(stages, Mapping):
            raise TypeError("stages must be a mapping")

        if not stages:
            raise ValueError("stages must not be empty")

        if not isinstance(definition, PipelineDefinition):
            raise TypeError("definition must be a PipelineDefinition")

        if set(definition.execution_order) != set(stages):
            raise ValueError(
                "stages must contain exactly the stage IDs of the "
                "pipeline's execution order"
            )

        if not isinstance(job_store, JobStore):
            raise TypeError("job_store must implement JobStore")

        if isinstance(lease_seconds, bool) or not isinstance(
            lease_seconds, (int, float)
        ):
            raise TypeError("lease_seconds must be a number")

        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("lease_seconds must be finite and greater than zero")

        if verdict_stage_id is not None and not isinstance(
            verdict_stage_id, str
        ):
            raise TypeError("verdict_stage_id must be a string")

        if verdict_stage_id is not None:
            execution_order = definition.execution_order

            if verdict_stage_id not in execution_order:
                raise ValueError(
                    f"verdict_stage_id {verdict_stage_id!r} "
                    "is not a stage of the pipeline"
                )

            if verdict_stage_id != execution_order[-1]:
                raise ValueError(
                    f"verdict_stage_id {verdict_stage_id!r} "
                    "must be the last stage in the execution order"
                )

        self._stages = dict(stages)
        self._definition = definition
        self._stage_order = definition.execution_order
        self._job_store = job_store
        self._lease_seconds = lease_seconds
        self._verdict_stage_id = verdict_stage_id

    def run(self, *, job_id: str, worker_id: str) -> None:
        """Claim a job and run its stages in the configured order."""

        grant = self._job_store.claim(
            job_id,
            worker_id=worker_id,
            lease_seconds=self._lease_seconds,
        )

        if grant is None:
            raise RuntimeError(
                f"Could not claim job {job_id!r}"
            )

        fencing_token = grant.fencing_token

        # Artefacts produced so far, kept separately per stage.
        outputs_by_stage = {}

        for stage_id in self._stage_order:
            self._job_store.set_current_stage(
                job_id,
                fencing_token=fencing_token,
                stage_id=stage_id,
            )

            # Only the outputs of the stage's declared dependencies.
            stage_inputs = {}

            for dependency in self._definition.dependencies_for(stage_id):
                for artefact_ref in outputs_by_stage[dependency]:
                    key = f"{artefact_ref.stage_id}.{artefact_ref.name}"
                    stage_inputs[key] = artefact_ref

            context = StageContext(
                job_id=job_id,
                stage_id=stage_id,
                iteration=0,
                inputs=stage_inputs,
            )

            try:
                result = self._stages[stage_id].run(context)

                if not isinstance(result, StageResult):
                    raise TypeError(
                        f"Stage {stage_id!r} must return a StageResult"
                    )

                self._check_verdict_contract(stage_id, result)
            except PermanentStageError as error:
                self._job_store.fail(
                    job_id,
                    fencing_token=fencing_token,
                    error={**error.to_dict(), "stage_id": stage_id},
                )
                return
            except TransientStageError:
                raise
            except Exception as error:
                self._job_store.fail(
                    job_id,
                    fencing_token=fencing_token,
                    error={
                        "type": type(error).__name__,
                        "kind": "permanent",
                        "message": str(error),
                        "stage_id": stage_id,
                    },
                )
                return

            outputs_by_stage[stage_id] = tuple(result.outputs)

            self._job_store.mark_stage_completed(
                job_id,
                fencing_token=fencing_token,
                stage_id=stage_id,
            )

            if stage_id == self._verdict_stage_id:
                self._job_store.complete(
                    job_id,
                    fencing_token=fencing_token,
                    verdict=result.verdict,
                )

    def _check_verdict_contract(
        self, stage_id: str, result: StageResult
    ) -> None:
        """Only the verdict stage may return a verdict, and it must."""

        if self._verdict_stage_id is None:
            return

        if stage_id == self._verdict_stage_id:
            if result.verdict is None:
                raise ValueError(f"Stage {stage_id!r} must return a verdict")
        elif result.verdict is not None:
            raise ValueError(f"Stage {stage_id!r} must not return a verdict")
