import pytest

from tests.api.conftest import make_zip


def _upload(client, data=None, name="proj.zip", description="it crashes", headers=True):
    return client.post(
        "/api/jobs",
        files={"file": (name, data if data is not None else make_zip(), "application/zip")},
        data={"description": description},
        headers=client.csrf if headers else {},
    )


def test_upload_requires_a_session(env):
    response = env.client().post("/api/jobs", files={"file": ("p.zip", make_zip())})

    assert response.status_code == 401


def test_upload_requires_the_csrf_token(env):
    assert _upload(env.signed_in(), headers=False).status_code == 403


def test_upload_creates_a_pending_job_and_says_why_it_has_not_started(env):
    response = _upload(env.signed_in())

    body = response.json()
    assert response.status_code == 201
    assert body["state"] == "PENDING"
    assert body["note_code"] == "no_worker"
    assert body["description"] == "it crashes"
    assert [s["status"] for s in body["stages"]] == ["pending", "pending"]


@pytest.mark.parametrize(
    ("data", "name", "message"),
    [
        (b"not a zip", "p.zip", "The file is not a valid ZIP archive."),
        (make_zip({"../evil.py": "x", "a.py": "y"}), "p.zip", "The archive contains an unsafe file path."),
        (make_zip({"readme.md": "x"}), "p.zip", "The archive contains no Python (.py) files."),
        (make_zip(), "p.txt", "Upload a .zip archive."),
    ],
)
def test_invalid_uploads_are_refused_with_a_clear_message(env, data, name, message):
    client = env.signed_in()

    response = _upload(client, data, name)

    assert response.status_code == 422
    assert response.json()["error"]["fields"]["file"] == message
    assert client.get("/api/jobs").json() == {"jobs": []}


def test_an_oversized_upload_is_refused(env):
    big = b"PK" + b"0" * (1024 * 1024 + 10)

    assert _upload(env.signed_in(), big).status_code == 413


def test_a_user_sees_their_job_in_the_list_and_by_id(env):
    client = env.signed_in()
    job_id = _upload(client).json()["job_id"]

    assert [j["job_id"] for j in client.get("/api/jobs").json()["jobs"]] == [job_id]
    assert client.get(f"/api/jobs/{job_id}").json()["job_id"] == job_id


def test_another_user_cannot_see_open_or_download_a_job(env):
    alice = env.signed_in("alice@example.com")
    job_id = _upload(alice).json()["job_id"]
    bob = env.signed_in("bob@example.com")

    assert bob.get(f"/api/jobs/{job_id}").status_code == 404
    assert bob.get(f"/api/jobs/{job_id}/patch").status_code == 404
    assert bob.get("/api/jobs").json() == {"jobs": []}
    assert bob.get(f"/api/jobs/{job_id}").json() == bob.get("/api/jobs/does-not-exist").json()


def test_job_endpoints_require_a_session(env):
    alice = env.signed_in()
    job_id = _upload(alice).json()["job_id"]
    anonymous = env.client()

    assert anonymous.get("/api/jobs").status_code == 401
    assert anonymous.get(f"/api/jobs/{job_id}").status_code == 401
    assert anonymous.get(f"/api/jobs/{job_id}/patch").status_code == 401


def test_there_is_no_patch_until_a_stage_provides_one(env):
    client = env.signed_in()
    job_id = _upload(client).json()["job_id"]

    response = client.get(f"/api/jobs/{job_id}/patch")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_the_note_follows_the_worker_state_and_running_needs_a_claim(env):
    client = env.signed_in()
    job_id = _upload(client).json()["job_id"]

    env.app_store.record_worker("w1", env.clock(), pipeline_connected=False)
    assert client.get(f"/api/jobs/{job_id}").json()["note_code"] == "pipeline_not_connected"

    env.app_store.record_worker("w1", env.clock(), pipeline_connected=True)
    body = client.get(f"/api/jobs/{job_id}").json()
    assert body["state"] == "PENDING" and body["note_code"] == "waiting_for_worker"

    env.job_store.claim(job_id, worker_id="w1", lease_seconds=60)
    body = client.get(f"/api/jobs/{job_id}").json()
    assert body["state"] == "RUNNING" and body["note"] is None


# --- pages ---


@pytest.mark.parametrize("path", ["/", "/dashboard", "/upload", "/history", "/progress", "/results"])
def test_protected_pages_redirect_anonymous_visitors_to_login(env, path):
    response = env.client().get(path, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


@pytest.mark.parametrize("path", ["/", "/dashboard", "/upload", "/history", "/progress", "/results"])
def test_protected_pages_load_for_a_signed_in_user(env, path):
    response = env.signed_in().get(path)

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_login_and_register_pages_are_public_and_signed_in_users_are_redirected(env):
    anonymous = env.client()
    assert anonymous.get("/login").status_code == 200
    assert anonymous.get("/register").status_code == 200

    response = env.signed_in().get("/login", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/dashboard"


def test_pages_use_no_inline_scripts_or_styles(env):
    for path in ["/login", "/register"]:
        html = env.client().get(path).text
        assert "<script>" not in html
        assert " style=" not in html
        assert 'src="/static/' in html


def test_static_assets_are_served(env):
    client = env.client()

    assert client.get("/static/app.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200
