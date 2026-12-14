"""Records and errors shared by the application services and their stores."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class User:
    """A user as the application shows it. It never carries the password."""

    user_id: int
    email: str
    created_at: datetime


@dataclass(frozen=True)
class StoredUser:
    """A user row including the password hash. Only AuthService reads it."""

    user_id: int
    email: str
    password_hash: str
    created_at: datetime
    is_active: bool


@dataclass(frozen=True)
class SessionRecord:
    token_hash: str
    user_id: int
    csrf_token: str
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class Submission:
    """A repair request, linked to the user who made it."""

    job_id: str
    user_id: int
    filename: str
    description: str
    workdir: str
    created_at: datetime


@dataclass(frozen=True)
class WorkerInfo:
    worker_id: str
    last_seen: datetime
    pipeline_connected: bool


class ApplicationError(Exception):
    """Base class of errors the API turns into a response."""


class ValidationFailed(ApplicationError):
    """Input was refused. `errors` maps a field name to a message."""

    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = dict(errors)


class EmailAlreadyRegistered(ApplicationError):
    pass


class AuthenticationFailed(ApplicationError):
    """Wrong email or password, or an unusable account. Deliberately vague."""


class TooManyAttempts(ApplicationError):
    pass


class NotAuthenticated(ApplicationError):
    """No valid session."""


class NotFound(ApplicationError):
    """The thing does not exist, or belongs to someone else."""
