"""Registration, login, logout and session checks.

Passwords are stored only as scrypt hashes. A session is a random token
that the browser keeps in a cookie; only its SHA-256 hash is stored, so a
copy of the database does not give anyone a working session. Each session
also has a CSRF token that the browser must send back with every request
that changes something.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from apr.application.models import (
    AuthenticationFailed,
    EmailAlreadyRegistered,
    NotAuthenticated,
    SessionRecord,
    StoredUser,
    TooManyAttempts,
    User,
    ValidationFailed,
)
from apr.infrastructure.password_hasher import hash_password, verify_password

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DUMMY_HASH = hash_password("a password nobody has")


class AuthStore(Protocol):
    def add_user(self, email: str, password_hash: str, created_at: datetime) -> StoredUser: ...
    def get_user_by_email(self, email: str) -> StoredUser | None: ...
    def get_user(self, user_id: int) -> StoredUser | None: ...
    def add_session(self, record: SessionRecord) -> None: ...
    def get_session(self, token_hash: str) -> SessionRecord | None: ...
    def delete_session(self, token_hash: str) -> None: ...
    def record_failed_login(self, key: str, at: datetime) -> None: ...
    def count_failed_logins(self, key: str, since: datetime) -> int: ...
    def clear_failed_logins(self, key: str) -> None: ...


@dataclass(frozen=True)
class AuthConfig:
    session_lifetime: timedelta = timedelta(hours=8)
    max_failed_logins: int = 5
    failed_login_window: timedelta = timedelta(minutes=15)
    min_password_length: int = 10
    max_password_length: int = 128


@dataclass(frozen=True)
class LoginResult:
    user: User
    session_token: str
    csrf_token: str
    expires_at: datetime


@dataclass(frozen=True)
class AuthenticatedSession:
    user: User
    csrf_token: str


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def normalize_email(email: str) -> str:
    return email.strip().lower()


class AuthService:
    def __init__(
        self,
        store: AuthStore,
        clock: Callable[[], datetime],
        config: AuthConfig | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._config = config or AuthConfig()

    def register(self, email: str, password: str, password_confirmation: str) -> User:
        errors: dict[str, str] = {}
        email = normalize_email(email) if isinstance(email, str) else ""

        if not _EMAIL.match(email) or len(email) > 254:
            errors["email"] = "Enter a valid email address."

        if not isinstance(password, str) or len(password) < self._config.min_password_length:
            errors["password"] = (
                f"The password must be at least {self._config.min_password_length} characters."
            )
        elif len(password) > self._config.max_password_length:
            errors["password"] = (
                f"The password must be at most {self._config.max_password_length} characters."
            )
        elif password != password_confirmation:
            errors["password_confirmation"] = "The passwords do not match."

        if errors:
            raise ValidationFailed(errors)

        stored = self._store.add_user(email, hash_password(password), self._clock())
        return User(stored.user_id, stored.email, stored.created_at)

    def login(self, email: str, password: str, client: str) -> LoginResult:
        now = self._clock()
        email = normalize_email(email) if isinstance(email, str) else ""
        key = f"{client}|{email}"
        recent = self._store.count_failed_logins(
            key, now - self._config.failed_login_window
        )

        if recent >= self._config.max_failed_logins:
            raise TooManyAttempts("Too many failed attempts. Try again later.")

        stored = self._store.get_user_by_email(email)
        candidate = stored.password_hash if stored else _DUMMY_HASH
        password_ok = isinstance(password, str) and len(password) <= self._config.max_password_length and verify_password(password, candidate)

        if stored is None or not stored.is_active or not password_ok:
            self._store.record_failed_login(key, now)
            raise AuthenticationFailed("Incorrect email or password.")

        self._store.clear_failed_logins(key)
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        expires = now + self._config.session_lifetime
        self._store.add_session(
            SessionRecord(_hash_token(token), stored.user_id, csrf, now, expires)
        )

        return LoginResult(
            user=User(stored.user_id, stored.email, stored.created_at),
            session_token=token,
            csrf_token=csrf,
            expires_at=expires,
        )

    def authenticate(self, session_token: str | None) -> AuthenticatedSession:
        if not session_token:
            raise NotAuthenticated("Sign in to continue.")

        token_hash = _hash_token(session_token)
        record = self._store.get_session(token_hash)

        if record is None:
            raise NotAuthenticated("Sign in to continue.")

        if record.expires_at <= self._clock():
            self._store.delete_session(token_hash)
            raise NotAuthenticated("Your session has expired.")

        stored = self._store.get_user(record.user_id)

        if stored is None or not stored.is_active:
            self._store.delete_session(token_hash)
            raise NotAuthenticated("Sign in to continue.")

        return AuthenticatedSession(
            user=User(stored.user_id, stored.email, stored.created_at),
            csrf_token=record.csrf_token,
        )

    def logout(self, session_token: str | None) -> None:
        if session_token:
            self._store.delete_session(_hash_token(session_token))

    @staticmethod
    def csrf_matches(expected: str, supplied: str | None) -> bool:
        return bool(supplied) and hmac.compare_digest(expected, supplied)
