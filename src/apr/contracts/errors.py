"""Error types that a pipeline stage is allowed to raise.

A stage reports a technical failure by raising an exception, not by
returning a result. The Pipeline Orchestrator reads the type of the
exception to decide what to do:

* TransientStageError -> the failure may disappear if the operation is
  repeated (timeout, rate limit, temporary service failure).
* PermanentStageError -> repeating the operation cannot help (invalid
  input, confirmed missing repository).
* Any other exception -> treated as a permanent error.

A verdict such as REJECTED is NOT an error. It is a valid stage result.
"""

class StageError(Exception):
    """Base class for errors raised by pipeline stages.

    Do not raise this class directly. Raise one of its subclasses so
    the Orchestrator can decide whether retrying makes sense.
    """

    kind: str = "permanent"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

    def to_dict(self) -> dict[str, str]:
        """Return a JSON-friendly description of the error."""
        return {
            "type": type(self).__name__,
            "kind": self.kind,
            "message": self.message,
        }


class TransientStageError(StageError):
    """A failure that may succeed if the operation is repeated."""

    kind = "transient"


class PermanentStageError(StageError):
    """A failure that repeating the operation cannot fix."""

    kind = "permanent"
