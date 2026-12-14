"""Builds the application from settings. Run with:

    python -m uvicorn --factory apr.entrypoints.api:build_app

The pipeline is not started here. See apr.entrypoints.worker.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from apr.api.app import Services, create_app
from apr.api.settings import Settings
from apr.application.auth_service import AuthConfig, AuthService
from apr.application.repair_service import RepairService
from apr.infrastructure.safe_archive import ArchiveLimits
from apr.infrastructure.sqlite_app_store import SQLiteAppStore
from apr.infrastructure.sqlite_job_store import SQLiteJobStore
from apr.orchestration.default_pipeline import build_default_pipeline_definition


def _now() -> datetime:
    return datetime.now(timezone.utc)


def build_services(settings: Settings, clock=_now) -> Services:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    app_store = SQLiteAppStore(settings.app_db)
    job_store = SQLiteJobStore(settings.jobs_db, clock=clock)
    limits = ArchiveLimits(
        max_archive_bytes=settings.max_upload_mb * 1024 * 1024,
        max_files=settings.max_files,
        max_file_bytes=settings.max_unpacked_mb * 1024 * 1024,
        max_total_bytes=settings.max_unpacked_mb * 1024 * 1024,
        max_ratio=200,
    )
    return Services(
        auth=AuthService(
            app_store, clock, AuthConfig(session_lifetime=timedelta(hours=settings.session_hours))
        ),
        repair=RepairService(
            job_store=job_store,
            submissions=app_store,
            workspace_root=settings.workspace_root,
            stage_order=build_default_pipeline_definition().execution_order,
            limits=limits,
            clock=clock,
        ),
        settings=settings,
    )


def build_app():
    settings = Settings.from_env()
    return create_app(build_services(settings))

