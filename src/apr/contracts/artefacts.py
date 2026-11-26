
"""Contracts for artefacts produced and consumed by pipeline stages."""

from __future__ import annotations

from dataclasses import dataclass

from apr.contracts.ids import JobId, StageId


@dataclass(frozen=True)
class ArtefactRef:
    """A reference to an artefact stored outside the pipeline stage.

    The artefact identity is determined by:
    job_id, stage_id, name and iteration.

    uri identifies where the content is stored.
    media_type describes the content format.
    """

    job_id: JobId
    stage_id: StageId
    name: str
    iteration: int
    uri: str
    media_type: str

    def __post_init__(self) -> None:
        if not isinstance(self.job_id, str) or not self.job_id:
            raise TypeError("job_id must be a non-empty string")

        if not isinstance(self.stage_id, str) or not self.stage_id:
            raise TypeError("stage_id must be a non-empty string")

        if not isinstance(self.name, str) or not self.name:
            raise TypeError("name must be a non-empty string")

        if (
            not isinstance(self.iteration, int)
            or isinstance(self.iteration, bool)
            or self.iteration < 0
        ):
            raise ValueError("iteration must be a non-negative integer")

        if not isinstance(self.uri, str) or not self.uri:
            raise TypeError("uri must be a non-empty string")

        if not isinstance(self.media_type, str) or not self.media_type:
            raise TypeError("media_type must be a non-empty string")
