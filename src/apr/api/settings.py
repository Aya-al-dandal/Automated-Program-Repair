"""Settings read from environment variables. Nothing secret is hardcoded."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    cookie_secure: bool = True
    max_upload_mb: int = 20
    max_files: int = 5000
    max_unpacked_mb: int = 200
    session_hours: int = 8

    @property
    def app_db(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def jobs_db(self) -> Path:
        return self.data_dir / "jobs.db"

    @property
    def workspace_root(self) -> Path:
        return self.data_dir / "workspaces"

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            data_dir=Path(os.environ.get("APR_DATA_DIR", "./data")).resolve(),
            # Secure cookies need HTTPS. Turn them off only for local HTTP.
            cookie_secure=_flag("APR_COOKIE_SECURE", True),
            max_upload_mb=int(os.environ.get("APR_MAX_UPLOAD_MB", "20")),
            max_files=int(os.environ.get("APR_MAX_FILES", "5000")),
            max_unpacked_mb=int(os.environ.get("APR_MAX_UNPACKED_MB", "200")),
            session_hours=int(os.environ.get("APR_SESSION_HOURS", "8")),
        )
