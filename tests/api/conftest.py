from __future__ import annotations

import io
import zipfile
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from apr.api.app import Services, create_app
from apr.api.settings import Settings
from apr.application.auth_service import AuthConfig, AuthService
from apr.application.repair_service import RepairService
from apr.infrastructure.safe_archive import ArchiveLimits
from apr.infrastructure.sqlite_app_store import SQLiteAppStore
from apr.infrastructure.sqlite_job_store import SQLiteJobStore
from tests.fakes.clock import FakeClock

PASSWORD = "a-good-password-1"
ORDER = ("S1", "S2")


def make_zip(files=None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in (files or {"m.py": "x = 1\n"}).items():
            archive.writestr(name, content)
    return buffer.getvalue()


class Env:
    def __init__(self, tmp_path, max_upload_mb=1, cookie_secure=False):
        self.clock = FakeClock()
        self.settings = Settings(
            data_dir=tmp_path, cookie_secure=cookie_secure, max_upload_mb=max_upload_mb
        )
        self.app_store = SQLiteAppStore(self.settings.app_db)
        self.job_store = SQLiteJobStore(self.settings.jobs_db, clock=self.clock)
        self.services = Services(
            auth=AuthService(self.app_store, self.clock, AuthConfig()),
            repair=RepairService(
                job_store=self.job_store,
                submissions=self.app_store,
                workspace_root=self.settings.workspace_root,
                stage_order=ORDER,
                limits=ArchiveLimits(1_000_000, 100, 500_000, 2_000_000, 200),
                clock=self.clock,
            ),
            settings=self.settings,
        )
        self.app = create_app(self.services, clock=self.clock)

    def client(self) -> TestClient:
        return TestClient(self.app)

    def signed_in(self, email="alice@example.com"):
        client = self.client()
        client.post(
            "/api/auth/register",
            json={"email": email, "password": PASSWORD, "password_confirmation": PASSWORD},
        )
        login = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
        client.csrf = {"X-CSRF-Token": login.json()["csrf_token"]}
        return client


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)
