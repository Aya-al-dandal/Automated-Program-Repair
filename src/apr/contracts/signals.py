"""Signals that a stage can send to the Pipeline Orchestrator.

A signal asks the Orchestrator to repeat part of a bounded loop. It is
data, not an action: a stage never calls another stage and never counts
loop iterations. The Orchestrator decides what to do with the signal and
enforces the iteration cap.

The two kinds come from the feedback paths of the pipeline design:

* EVIDENCE_GAP   -> sent by S12 to ask for another pass from S9.
* REPAIR_FAILURE -> sent by S17 to ask for another pass from S15.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class SignalKind(StrEnum):
    """The kind of feedback a stage asks the Orchestrator to act on."""

    EVIDENCE_GAP = "EVIDENCE_GAP"
    REPAIR_FAILURE = "REPAIR_FAILURE"


@dataclass(frozen=True)
class Signal:
    """A feedback request from a stage.

    kind says which loop the stage is asking to repeat.
    reason is a short text chosen by the stage author. The contract only
    requires it to be a non-blank string; it does not define a list of
    valid reasons.
    """

    kind: SignalKind
    reason: str

    def __post_init__(self) -> None:
        if not isinstance(self.kind, SignalKind):
            raise TypeError("kind must be a SignalKind")

        if not isinstance(self.reason, str):
            raise TypeError("reason must be a string")

        if not self.reason.strip():
            raise ValueError("reason must not be blank")

    def to_dict(self) -> dict[str, str]:
        """Return a JSON-friendly dictionary."""
        return {"kind": self.kind.value, "reason": self.reason}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Signal:
        """Rebuild a Signal from a dictionary."""
        if not isinstance(data, dict):
            raise TypeError("data must be a dictionary")

        raw_kind = data["kind"]

        if not isinstance(raw_kind, str):
            raise TypeError("kind must be a string")

        return cls(kind=SignalKind(raw_kind), reason=data["reason"])
