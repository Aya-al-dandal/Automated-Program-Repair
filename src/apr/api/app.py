"""The HTTP layer: requests in, application services called, JSON out.

No pipeline logic lives here. The endpoints validate the request, check
the session, call AuthService or RepairService, and shape the answer.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, File, Form, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from urllib.parse import urlparse

from apr.api.settings import Settings
from apr.application.auth_service import AuthConfig, AuthenticatedSession, AuthService
from apr.application.models import (
    ApplicationError,
    AuthenticationFailed,
    EmailAlreadyRegistered,
    NotAuthenticated,
    NotFound,
    TooManyAttempts,
    ValidationFailed,
)
from apr.application.repair_service import VERDICT_TEXT, JobView, RepairService

COOKIE = "apr_session"
STATIC_DIR = Path(__file__).parent / "static"
PAGES = {
    "/": "dashboard.html",
    "/dashboard": "dashboard.html",
    "/upload": "upload.html",
    "/history": "history.html",
    "/progress": "progress.html",
    "/results": "results.html",
}
PUBLIC_PAGES = {"/login": "login.html", "/register": "register.html"}
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


class Credentials(BaseModel):
    email: str
    password: str


class Registration(BaseModel):
    email: str
    password: str
    password_confirmation: str


@dataclass(frozen=True)
class Services:
    auth: AuthService
    repair: RepairService
    settings: Settings


def _error(status: int, code: str, message: str, fields: dict | None = None) -> JSONResponse:
    body = {"error": {"code": code, "message": message}}
    if fields:
        body["error"]["fields"] = fields
    return JSONResponse(body, status_code=status)


def _job_json(view: JobView) -> dict:
    return {
        "job_id": view.job_id,
        "filename": view.filename,
        "description": view.description,
        "created_at": view.created_at.isoformat(),
        "state": view.state.value,
        "current_stage": view.current_stage,
        "last_completed_stage": view.last_completed_stage,
        "verdict": view.verdict.value if view.verdict else None,
        "verdict_text": VERDICT_TEXT[view.verdict] if view.verdict else None,
        "error": view.error,
        "stages": [{"stage_id": s.stage_id, "status": s.status} for s in view.stages],
        "note_code": view.note_code,
        "note": view.note,
    }


def create_app(services: Services, clock: Callable[[], datetime] | None = None) -> FastAPI:
    clock = clock or (lambda: datetime.now(timezone.utc))
    settings = services.settings
    auth, repair = services.auth, services.repair
    max_bytes = settings.max_upload_mb * 1024 * 1024
    app = FastAPI(title="APR", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def protect(request: Request, call_next):
        # Reject cross-site writes: a browser always sends Origin on them.
        if request.method in UNSAFE:
            origin = request.headers.get("origin")
            if origin and urlparse(origin).netloc != request.headers.get("host"):
                return _error(403, "bad_origin", "Cross-site request refused.")
            length = request.headers.get("content-length")
            if length and length.isdigit() and int(length) > max_bytes + 1024 * 1024:
                return _error(413, "too_large", "The upload is too large.")
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; script-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ValidationFailed)
    async def _validation(_, error: ValidationFailed):
        return _error(422, "validation_failed", "Some fields are invalid.", error.errors)

    @app.exception_handler(EmailAlreadyRegistered)
    async def _taken(_, error):
        return _error(409, "email_taken", "This email is already registered.")

    @app.exception_handler(AuthenticationFailed)
    async def _auth_failed(_, error):
        return _error(401, "invalid_credentials", "Incorrect email or password.")

    @app.exception_handler(TooManyAttempts)
    async def _locked(_, error):
        return _error(429, "too_many_attempts", "Too many failed attempts. Try again later.")

    @app.exception_handler(NotAuthenticated)
    async def _unauth(_, error):
        return _error(401, "not_authenticated", "Sign in to continue.")

    @app.exception_handler(NotFound)
    async def _missing(_, error):
        return _error(404, "not_found", str(error) or "Not found.")

    # --- dependencies written as plain helpers ---

    def current(request: Request, *, write: bool = False) -> AuthenticatedSession:
        session = auth.authenticate(request.cookies.get(COOKIE))
        if write and not AuthService.csrf_matches(
            session.csrf_token, request.headers.get("x-csrf-token")
        ):
            raise _CsrfFailed()
        return session

    class _CsrfFailed(ApplicationError):
        pass

    @app.exception_handler(_CsrfFailed)
    async def _csrf(_, error):
        return _error(403, "csrf_failed", "The request could not be verified. Reload the page.")

    # --- auth ---

    @app.post("/api/auth/register", status_code=201)
    async def register(body: Registration):
        user = auth.register(body.email, body.password, body.password_confirmation)
        return {"user": {"user_id": user.user_id, "email": user.email}}

    @app.post("/api/auth/login")
    async def login(body: Credentials, request: Request, response: Response):
        client = request.client.host if request.client else "unknown"
        result = auth.login(body.email, body.password, client)
        response.set_cookie(
            COOKIE,
            result.session_token,
            max_age=int((result.expires_at - clock()).total_seconds()),
            httponly=True,
            secure=settings.cookie_secure,
            samesite="lax",
            path="/",
        )
        return {"user": {"user_id": result.user.user_id, "email": result.user.email},
                "csrf_token": result.csrf_token}

    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response):
        current(request, write=True)
        auth.logout(request.cookies.get(COOKIE))
        response.delete_cookie(COOKIE, path="/")
        return {"ok": True}

    @app.get("/api/auth/me")
    async def me(request: Request):
        session = current(request)
        return {"user": {"user_id": session.user.user_id, "email": session.user.email},
                "csrf_token": session.csrf_token}

    # --- jobs ---

    @app.post("/api/jobs", status_code=201)
    async def create_job(
        request: Request,
        file: UploadFile = File(...),
        description: str = Form(""),
    ):
        session = current(request, write=True)
        data = await file.read(max_bytes + 1)
        if len(data) > max_bytes:
            return _error(413, "too_large", "The uploaded file is larger than the allowed size.")
        job_id = repair.submit(session.user, file.filename or "", data, description)
        return _job_json(repair.get_job(session.user, job_id))

    @app.get("/api/jobs")
    async def list_jobs(request: Request):
        session = current(request)
        return {"jobs": [_job_json(v) for v in repair.list_jobs(session.user)]}

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: str, request: Request):
        session = current(request)
        return _job_json(repair.get_job(session.user, job_id))

    @app.get("/api/jobs/{job_id}/patch")
    async def get_patch(job_id: str, request: Request):
        session = current(request)
        data = repair.patch(session.user, job_id)
        return Response(
            data,
            media_type="text/x-diff",
            headers={"Content-Disposition": f'attachment; filename="{job_id}.patch"'},
        )

    # --- pages: the pages are static shells; the data comes from the API ---

    def page(name: str, protected: bool):
        async def handler(request: Request):
            try:
                if protected:
                    current(request)
                elif request.cookies.get(COOKIE):
                    auth.authenticate(request.cookies.get(COOKIE))
                    return RedirectResponse("/dashboard", status_code=303)
            except NotAuthenticated:
                if protected:
                    return RedirectResponse("/login", status_code=303)
            return FileResponse(STATIC_DIR / name, media_type="text/html")
        return handler

    for path, name in PAGES.items():
        app.add_api_route(path, page(name, True), methods=["GET"], include_in_schema=False)
    for path, name in PUBLIC_PAGES.items():
        app.add_api_route(path, page(name, False), methods=["GET"], include_in_schema=False)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app
