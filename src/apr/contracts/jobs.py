
"""Job states, verdicts and the public view of a job."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from apr.contracts.ids import JobId, StageId


class JobState(StrEnum):
    """The execution state of a pipeline job."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"

    @property
    def is_final(self) -> bool:
        """Return True when no further execution is expected."""
        return self in (JobState.COMPLETED, JobState.FAILED)


class Verdict(StrEnum):
    """The repair verdict produced by stage S18.1."""

    PLAUSIBLE = "PLAUSIBLE"
    REJECTED = "REJECTED"
    NEEDS_REVIEW = "NEEDS_REVIEW"


@dataclass(frozen=True)
class JobStatus:
    """Public status information returned for a job.

    COMPLETED requires a verdict and no error.
    FAILED requires an error and no verdict.
    PENDING and RUNNING have neither.

    The error mapping is copied and exposed as read-only data.
    """

    job_id: JobId
    state: JobState
    current_stage: StageId | None = None
    last_completed_stage: StageId | None = None
    verdict: Verdict | None = None
    error: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.job_id, str) or not self.job_id:
            raise TypeError("job_id must be a non-empty string")

        if not isinstance(self.state, JobState):
            raise TypeError("state must be a JobState")

        if self.current_stage is not None and not isinstance(self.current_stage, str):
            raise TypeError("current_stage must be a string or None")

        if self.last_completed_stage is not None and not isinstance(
            self.last_completed_stage, str
        ):
            raise TypeError("last_completed_stage must be a string or None")

        if self.verdict is not None and not isinstance(self.verdict, Verdict):
            raise TypeError("verdict must be a Verdict or None")

        if self.error is not None:
            if not isinstance(self.error, Mapping):
                raise TypeError("error must be a mapping or None")

            if not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in self.error.items()
            ):
                raise TypeError("error keys and values must be strings")

            object.__setattr__(
                self,
                "error",
                MappingProxyType(dict(self.error)),
            )

        if self.state is JobState.COMPLETED and self.verdict is None:
            raise ValueError("a COMPLETED job must have a verdict")

        if self.state is not JobState.COMPLETED and self.verdict is not None:
            raise ValueError("only a COMPLETED job can have a verdict")

        if self.state is JobState.FAILED and self.error is None:
            raise ValueError("a FAILED job must have an error")

        if self.state is not JobState.FAILED and self.error is not None:
            raise ValueError("only a FAILED job can have an error")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dictionary."""
        return {
            "job_id": self.job_id,
            "state": self.state.value,
            "current_stage": self.current_stage,
            "last_completed_stage": self.last_completed_stage,
            "verdict": self.verdict.value if self.verdict else None,
            "error": dict(self.error) if self.error is not None else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JobStatus:
        """Rebuild a JobStatus from a dictionary."""
        if not isinstance(data, dict):
            raise TypeError("data must be a dictionary")

        verdict = data.get("verdict")

        return cls(
            job_id=data["job_id"],
            state=JobState(data["state"]),
            current_stage=data.get("current_stage"),
            last_completed_stage=data.get("last_completed_stage"),
            verdict=Verdict(verdict) if verdict is not None else None,
            error=data.get("error"),
        )
