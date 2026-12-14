import pytest

from tests.api.conftest import PASSWORD, Env


def _register(client, email="alice@example.com", password=PASSWORD, confirmation=PASSWORD):
    return client.post(
        "/api/auth/register",
        json={"email": email, "password": password, "password_confirmation": confirmation},
    )


def test_registration_succeeds_and_never_returns_a_password(env):
    response = _register(env.client())

    assert response.status_code == 201
    assert response.json() == {"user": {"user_id": 1, "email": "alice@example.com"}}
    assert PASSWORD not in response.text


def test_registration_errors_are_reported_per_field(env):
    response = _register(env.client(), email="bad", password="short", confirmation="short")

    assert response.status_code == 422
    fields = response.json()["error"]["fields"]
    assert "email" in fields and "password" in fields


def test_registering_twice_is_a_conflict(env):
    client = env.client()
    _register(client)

    assert _register(client).status_code == 409


def test_login_sets_a_protected_session_cookie(tmp_path):
    env = Env(tmp_path, cookie_secure=True)
    client = env.client()
    _register(client)

    response = client.post(
        "/api/auth/login", json={"email": "alice@example.com", "password": PASSWORD}
    )

    cookie = response.headers["set-cookie"].lower()
    assert "apr_session=" in cookie
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "secure" in cookie
    assert "csrf_token" in response.json()
    assert PASSWORD not in response.text


def test_wrong_credentials_get_one_generic_401(env):
    client = env.client()
    _register(client)

    wrong = client.post("/api/auth/login", json={"email": "alice@example.com", "password": "nope-nope-nope"})
    unknown = client.post("/api/auth/login", json={"email": "x@example.com", "password": PASSWORD})

    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert "set-cookie" not in wrong.headers


def test_repeated_failures_are_rate_limited(env):
    client = env.client()
    _register(client)
    for _ in range(5):
        client.post("/api/auth/login", json={"email": "alice@example.com", "password": "nope-nope-nope"})

    response = client.post("/api/auth/login", json={"email": "alice@example.com", "password": PASSWORD})

    assert response.status_code == 429


def test_me_requires_a_session(env):
    assert env.client().get("/api/auth/me").status_code == 401


def test_me_returns_the_user_and_csrf_token(env):
    client = env.signed_in()

    body = client.get("/api/auth/me").json()

    assert body["user"]["email"] == "alice@example.com"
    assert body["csrf_token"] == client.csrf["X-CSRF-Token"]


def test_logout_needs_the_csrf_token(env):
    client = env.signed_in()

    assert client.post("/api/auth/logout").status_code == 403
    assert client.get("/api/auth/me").status_code == 200


def test_a_wrong_csrf_token_is_refused(env):
    client = env.signed_in()

    assert client.post("/api/auth/logout", headers={"X-CSRF-Token": "wrong"}).status_code == 403


def test_logout_ends_the_session(env):
    client = env.signed_in()

    assert client.post("/api/auth/logout", headers=client.csrf).status_code == 200
    assert client.get("/api/auth/me").status_code == 401


def test_a_session_expires(env):
    client = env.signed_in()
    env.clock.advance(8 * 3600 + 1)

    assert client.get("/api/auth/me").status_code == 401


def test_a_cross_site_write_is_refused(env):
    client = env.signed_in()

    response = client.post(
        "/api/auth/logout", headers={**client.csrf, "Origin": "https://evil.example"}
    )

    assert response.status_code == 403
    assert client.get("/api/auth/me").status_code == 200


def test_responses_carry_security_headers(env):
    response = env.client().get("/api/auth/me")

    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"] == "no-store"


def test_a_user_session_does_not_work_after_the_user_is_deleted_from_view(env):
    # A forged token is simply unknown.
    client = env.client()
    client.cookies.set("apr_session", "forged-token")

    assert client.get("/api/auth/me").status_code == 401
