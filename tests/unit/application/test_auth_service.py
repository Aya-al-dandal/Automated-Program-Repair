from datetime import timedelta

import pytest

from apr.application.auth_service import AuthConfig, AuthService
from apr.application.models import (
    AuthenticationFailed,
    EmailAlreadyRegistered,
    NotAuthenticated,
    TooManyAttempts,
    ValidationFailed,
)
from apr.infrastructure.sqlite_app_store import SQLiteAppStore
from tests.fakes.clock import FakeClock

PASSWORD = "a-good-password-1"


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def store(tmp_path):
    return SQLiteAppStore(tmp_path / "app.db")


@pytest.fixture
def auth(store, clock):
    return AuthService(store, clock)


def _register(auth, email="Ayah@Example.com"):
    return auth.register(email, PASSWORD, PASSWORD)


def test_registration_normalizes_the_email_and_hides_the_password(auth):
    user = _register(auth)

    assert user.email == "ayah@example.com"
    assert not hasattr(user, "password_hash")


def test_the_password_is_stored_only_as_a_hash(auth, store):
    _register(auth)

    stored = store.get_user_by_email("ayah@example.com")

    assert PASSWORD not in stored.password_hash
    assert stored.password_hash.startswith("scrypt$")


@pytest.mark.parametrize(
    ("email", "password", "confirmation", "field"),
    [
        ("not-an-email", PASSWORD, PASSWORD, "email"),
        ("", PASSWORD, PASSWORD, "email"),
        ("a@example.com", "short", "short", "password"),
        ("a@example.com", "x" * 129, "x" * 129, "password"),
        ("a@example.com", PASSWORD, PASSWORD + "!", "password_confirmation"),
    ],
)
def test_invalid_registration_input_is_reported_per_field(
    auth, email, password, confirmation, field
):
    with pytest.raises(ValidationFailed) as raised:
        auth.register(email, password, confirmation)

    assert field in raised.value.errors


def test_registering_the_same_email_twice_is_refused(auth):
    _register(auth)

    with pytest.raises(EmailAlreadyRegistered):
        _register(auth, "AYAH@example.com")


def test_login_returns_a_session_that_authenticates(auth):
    user = _register(auth)

    result = auth.login("ayah@example.com", PASSWORD, "1.2.3.4")
    session = auth.authenticate(result.session_token)

    assert session.user == user
    assert session.csrf_token == result.csrf_token


def test_the_session_token_is_not_stored_in_the_clear(auth, store):
    _register(auth)
    result = auth.login("ayah@example.com", PASSWORD, "c")

    assert store.get_session(result.session_token) is None


def test_a_wrong_password_and_an_unknown_email_fail_the_same_way(auth):
    _register(auth)

    with pytest.raises(AuthenticationFailed) as wrong:
        auth.login("ayah@example.com", "wrong-password-1", "c")
    with pytest.raises(AuthenticationFailed) as unknown:
        auth.login("nobody@example.com", PASSWORD, "c")

    assert str(wrong.value) == str(unknown.value)


def test_repeated_failures_lock_out_even_the_right_password(auth):
    _register(auth)
    for _ in range(5):
        with pytest.raises(AuthenticationFailed):
            auth.login("ayah@example.com", "wrong-password-1", "c")

    with pytest.raises(TooManyAttempts):
        auth.login("ayah@example.com", PASSWORD, "c")


def test_the_lockout_ends_after_the_window(auth, clock):
    _register(auth)
    for _ in range(5):
        with pytest.raises(AuthenticationFailed):
            auth.login("ayah@example.com", "wrong-password-1", "c")

    clock.advance(16 * 60)

    assert auth.login("ayah@example.com", PASSWORD, "c").user.email == "ayah@example.com"


def test_a_successful_login_resets_the_failure_count(auth):
    _register(auth)
    for _ in range(4):
        with pytest.raises(AuthenticationFailed):
            auth.login("ayah@example.com", "wrong-password-1", "c")
    auth.login("ayah@example.com", PASSWORD, "c")

    for _ in range(4):
        with pytest.raises(AuthenticationFailed):
            auth.login("ayah@example.com", "wrong-password-1", "c")


def test_a_lockout_for_one_client_does_not_lock_another(auth):
    _register(auth)
    for _ in range(5):
        with pytest.raises(AuthenticationFailed):
            auth.login("ayah@example.com", "wrong-password-1", "attacker")

    assert auth.login("ayah@example.com", PASSWORD, "owner")


def test_an_expired_session_is_refused(auth, clock):
    _register(auth)
    result = auth.login("ayah@example.com", PASSWORD, "c")

    clock.advance(8 * 3600 + 1)

    with pytest.raises(NotAuthenticated):
        auth.authenticate(result.session_token)


@pytest.mark.parametrize("token", [None, "", "not-a-real-token"])
def test_missing_or_unknown_tokens_are_refused(auth, token):
    with pytest.raises(NotAuthenticated):
        auth.authenticate(token)


def test_logout_ends_the_session(auth):
    _register(auth)
    result = auth.login("ayah@example.com", PASSWORD, "c")

    auth.logout(result.session_token)

    with pytest.raises(NotAuthenticated):
        auth.authenticate(result.session_token)


def test_csrf_comparison():
    assert AuthService.csrf_matches("abc", "abc") is True
    assert AuthService.csrf_matches("abc", "abd") is False
    assert AuthService.csrf_matches("abc", None) is False
    assert AuthService.csrf_matches("abc", "") is False
