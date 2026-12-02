
from __future__ import annotations

from pathlib import Path

from apr.contracts.artefacts import ArtefactRef
from apr.contracts.ids import JobId, StageId


class FilesystemArtefactStore:
    """Stores pipeline artefacts in the local filesystem."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).resolve()
        self._root.mkdir(parents=True, exist_ok=True)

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
        ref = self._build_ref(
            job_id=job_id,
            stage_id=stage_id,
            name=name,
            iteration=iteration,
            media_type=media_type,
        )

        path = self._path_from_ref(ref)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

        return ref

    def read(self, ref: ArtefactRef) -> bytes:
        expected_ref = self._build_ref(
            job_id=ref.job_id,
            stage_id=ref.stage_id,
            name=ref.name,
            iteration=ref.iteration,
            media_type=ref.media_type,
        )

        actual_path = self._path_from_ref(ref)
        expected_path = Path(expected_ref.uri)

        if actual_path != expected_path:
            raise ValueError(
                "artefact reference does not match artefact identity"
            )

        return actual_path.read_bytes()

    def _build_ref(
        self,
        *,
        job_id: JobId,
        stage_id: StageId,
        name: str,
        iteration: int,
        media_type: str,
    ) -> ArtefactRef:
        relative_path = (
            Path(job_id)
            / stage_id
            / f"iteration-{iteration}"
            / name
        )

        path = (self._root / relative_path).resolve()

        if not path.is_relative_to(self._root):
            raise ValueError("artefact path escapes storage root")

        return ArtefactRef(
            job_id=job_id,
            stage_id=stage_id,
            name=name,
            iteration=iteration,
            uri=str(path),
            media_type=media_type,
        )

    def _path_from_ref(self, ref: ArtefactRef) -> Path:
        path = Path(ref.uri).resolve()

        if not path.is_relative_to(self._root):
            raise ValueError("artefact reference is outside storage root")

        return path
