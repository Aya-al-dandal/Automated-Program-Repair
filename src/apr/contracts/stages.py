"""The contract between the Pipeline Orchestrator and a pipeline stage.

The Orchestrator builds a StageContext, calls Stage.run(), and receives a
StageResult. A stage reports a technical failure by raising
TransientStageError or PermanentStageError (see errors.py), never by
returning a result that says it failed.

A stage never decides which stage runs next and never calls another
stage. If it needs a loop to repeat, it returns a Signal.

The final stage (S18.1) returns its decision in StageResult.verdict. Every
other stage leaves verdict as None. The Orchestrator enforces this when it
is given a verdict stage, and then completes the job with that verdict.

Not decided yet (do not rely on any behaviour here):

* How stage configuration, such as a context-token budget, reaches a
  stage.
* Whether a Signal alone is enough feedback for a repeated stage, or
  more is needed.
* Whether the Orchestrator checks that a result's outputs belong to the
  right job and stage. This module does not.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from apr.contracts.artefacts import ArtefactRef
from apr.contracts.ids import JobId, StageId
from apr.contracts.jobs import Verdict
from apr.contracts.signals import Signal


def _check_count(name: str, value: object) -> None:
    """Reject anything that is not a non-negative int (bool is not an int here)."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"{name} must be an integer")

    if value < 0:
        raise ValueError(f"{name} must not be negative")


@dataclass(frozen=True)
class Cost:
    """What a stage run consumed, measured in tokens and calls.

    The Orchestrator adds the costs of several runs together. Input and
    output tokens are not separated yet.
    """

    tokens: int = 0
    calls: int = 0

    def __post_init__(self) -> None:
        _check_count("tokens", self.tokens)
        _check_count("calls", self.calls)

    def __add__(self, other: object) -> Cost:
        if not isinstance(other, Cost):
            return NotImplemented

        return Cost(
            tokens=self.tokens + other.tokens,
            calls=self.calls + other.calls,
        )


@dataclass(frozen=True)
class StageContext:
    """Everything the Orchestrator gives a stage for one run.

    iteration has the same meaning as ArtefactRef.iteration: 0 for a
    first run, and higher when a loop repeats the stage.

    inputs maps "<StageId>.<name>" to the ArtefactRef of an artefact that
    an earlier stage produced for the same job. The mapping is copied and
    exposed as read-only data.

    feedback is the Signal that caused this run to be repeated, or None
    on a first run.
    """

    job_id: JobId
    stage_id: StageId
    iteration: int
    inputs: Mapping[str, ArtefactRef] = field(default_factory=dict)
    feedback: Signal | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.job_id, str):
            raise TypeError("job_id must be a string")

        if not self.job_id:
            raise ValueError("job_id must not be empty")

        if not isinstance(self.stage_id, str):
            raise TypeError("stage_id must be a string")

        if not self.stage_id:
            raise ValueError("stage_id must not be empty")

        _check_count("iteration", self.iteration)

        if not isinstance(self.inputs, Mapping):
            raise TypeError("inputs must be a mapping")

        for key, ref in self.inputs.items():
            if not isinstance(key, str):
                raise TypeError("input keys must be strings")

            if not isinstance(ref, ArtefactRef):
                raise TypeError("input values must be ArtefactRef objects")

            if key != f"{ref.stage_id}.{ref.name}":
                raise ValueError(
                    f"input key {key!r} must be '<StageId>.<name>' "
                    f"of its artefact"
                )

            if ref.job_id != self.job_id:
                raise ValueError(
                    f"input {key!r} belongs to another job"
                )

        object.__setattr__(
            self,
            "inputs",
            MappingProxyType(dict(self.inputs)),
        )

        if self.feedback is not None and not isinstance(self.feedback, Signal):
            raise TypeError("feedback must be a Signal or None")


@dataclass(frozen=True)
class StageResult:
    """What a stage returns when it finishes without raising.

    outputs are references to the artefacts the stage wrote. Names must
    be unique inside one result. An empty tuple is allowed.

    signal asks the Orchestrator to repeat a loop, and is None otherwise.
    """

    outputs: tuple[ArtefactRef, ...] = ()
    cost: Cost = field(default_factory=Cost)
    signal: Signal | None = None
    verdict: Verdict | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.outputs, (tuple, list)):
            raise TypeError("outputs must be a tuple or a list")

        if not all(isinstance(ref, ArtefactRef) for ref in self.outputs):
            raise TypeError("outputs must contain only ArtefactRef objects")

        names = [ref.name for ref in self.outputs]
        if len(names) != len(set(names)):
            raise ValueError("output names must be unique")

        object.__setattr__(self, "outputs", tuple(self.outputs))

        if not isinstance(self.cost, Cost):
            raise TypeError("cost must be a Cost")

        if self.signal is not None and not isinstance(self.signal, Signal):
            raise TypeError("signal must be a Signal or None")

        if self.verdict is not None and not isinstance(self.verdict, Verdict):
            raise TypeError("verdict must be a Verdict or None")


@runtime_checkable
class Stage(Protocol):
    """A pipeline stage.

    A stage receives any services it needs, such as an ArtefactStore,
    through its constructor. run() must raise TransientStageError or
    PermanentStageError for a technical failure.
    """

    def run(self, context: StageContext) -> StageResult:
        """Run the stage once and return its result."""
        ...
