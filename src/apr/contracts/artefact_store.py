"""The interface through which stages write and read artefacts."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from apr.contracts.artefacts import ArtefactRef
from apr.contracts.ids import JobId, StageId


@runtime_checkable
class ArtefactStore(Protocol):
    """Writes artefact content and reads it back by reference."""

    def write(
        self,
        *,
        job_id: JobId,
        stage_id: StageId,
        name: str,
        iteration: int,
        content: bytes,
        media_type: str,
    ) -> ArtefactRef:
        """Store content and return a reference to it."""
        ...

    def read(self, ref: ArtefactRef) -> bytes:
        """Return the content that the reference points to."""
        ...
