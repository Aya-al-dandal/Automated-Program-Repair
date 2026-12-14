# Application layer: web interface, API and worker

This document describes what is implemented today and what is still waiting on other parts of the project.

## What works and what waits

| Area | Status |
|---|---|
| Registration, login, logout, sessions, CSRF | Implemented and tested |
| ZIP upload with validation and safe extraction | Implemented and tested |
| Job creation in the Job Store, ownership per user | Implemented and tested |
| Job list, status, per-stage progress, history | Implemented and tested |
| Verdict shown to the user (PLAUSIBLE is never called correct) | Implemented; shown once a job COMPLETES |
| Worker interface that accepts a `PipelineOrchestrator` | Implemented; **no runner is connected** |
| Running the real pipeline from an uploaded project | **Waits for the stages** (S1–S18.1 are not implemented) |
| Generated patch, generated tests, detected problem, validation details | **Waits for the stages** and for agreed artefact names. The patch endpoint answers 404 and the page says so |
| Execution sandbox (Docker) | **Not implemented.** Uploaded code is only unpacked, never run |
| Celery/RabbitMQ, lease heartbeat, retries | Not implemented (Worker design) |
| Roles | None. The project document defines no user roles |

The project document (`GradProject_Part1_final.docx`, section 1-4) states that a user interface is outside the research scope. This layer is therefore an addition. It follows FR1 (accept a repository archive with an optional defect description), FR16 and NFR7 (PLAUSIBLE is never reported as correct) and NFR1 (repository code runs only in the sandbox).

## Layout

```
src/apr/
  api/            HTTP only: app.py, settings.py, static/ (HTML, CSS, JS)
  application/    Business logic, no HTTP: auth_service, repair_service, models
  infrastructure/ password_hasher, safe_archive, sqlite_app_store
  workers/        worker.py (JobWorker, JobRunner protocol)
  entrypoints/    api.py (composition root), worker.py
```

Dependencies point one way: `api -> application -> (contracts, jobs)`. The API never imports the `PipelineOrchestrator`.

## How the application reaches the pipeline

1. `POST /api/jobs` validates the upload, unpacks it into `data/workspaces/<user_id>/<job_id>/project`, calls `JobStore.create(job_id)` and records the owner.
2. A worker (`JobWorker`) finds the oldest PENDING job and calls `runner.run(job_id=..., worker_id=...)`. A `PipelineOrchestrator` already has this signature and claims the job itself, so the job becomes RUNNING only when a worker has really taken it.
3. When the orchestrator was built with `verdict_stage_id="S18.1"`, the verdict returned by that stage completes the job.
4. The API only reads the job back with `JobStore.get`.

To connect the engine: build the `PipelineOrchestrator` and pass it as `runner` in `apr/entrypoints/worker.py`. Nothing in the application layer changes. Open point: a job carries no input in the Job Store yet, so how S1 learns the project path (`workdir` in the `submissions` table) is not decided.

### Why a job may stay pending

The job view carries a `note`:

- `no_worker`: no worker reported in the last 30 seconds.
- `pipeline_not_connected`: a worker is online but has no runner (today's situation).
- `waiting_for_worker`: a worker with a runner is online and has not picked the job up yet.

## Database (SQLite, `data/app.db`)

`users`, `sessions` (only the SHA-256 of the session token), `submissions` (job_id, owner, filename, description, workdir), `failed_logins`, `workers`. The Job Store keeps its own file, `data/jobs.db`, and knows nothing about users.

User isolation: every user-facing read filters by `user_id`. A job that belongs to someone else answers 404, the same as a job that does not exist.

## Authentication

- Passwords: scrypt (n=16384, r=8, p=1), random salt per user, constant-time compare, 10 to 128 characters.
- Session: random 256-bit token in an `HttpOnly`, `SameSite=Lax` cookie (`Secure` unless `APR_COOKIE_SECURE=false`), 8 hours by default.
- CSRF: every POST needs the `X-CSRF-Token` header returned by `/api/auth/login` and `/api/auth/me`. Writes that carry an `Origin` header from another host are refused.
- Login: one generic error for every failure, 5 failures per client and email in 15 minutes lock that pair for the window.
- Headers: CSP (`default-src 'self'`, no inline script or style), `X-Frame-Options: DENY`, `nosniff`, `Cache-Control: no-store` on `/api`.

## Upload handling

Limits come from the environment. The archive must be a real ZIP, within the size, file-count, per-file and unpacked-size limits and the compression-ratio limit; it must contain at least one `.py` file; entries with `..`, absolute paths, drive letters, backslashes, symbolic links, encryption or duplicate names are refused. Sizes are counted while writing, not only as declared. Extraction is all or nothing.

## API

| Method and path | Purpose |
|---|---|
| `POST /api/auth/register` | `{email, password, password_confirmation}` → 201, 409 if taken, 422 per field |
| `POST /api/auth/login` | `{email, password}` → cookie and `csrf_token`; 401 generic, 429 locked |
| `POST /api/auth/logout` | needs CSRF |
| `GET /api/auth/me` | current user and `csrf_token` |
| `POST /api/jobs` | multipart `file`, `description`; needs CSRF; 201, 413, 422 |
| `GET /api/jobs` | the user's jobs, newest first |
| `GET /api/jobs/{id}` | state, stages, verdict, error, `note` |
| `GET /api/jobs/{id}/patch` | patch download; 404 until a stage provides one |

Errors have the shape `{"error": {"code", "message", "fields"?}}`.

## Pages

`/login`, `/register`, `/dashboard`, `/upload`, `/progress?id=`, `/results?id=`, `/history`. Pages other than login and register redirect to `/login` without a session. The progress page polls every 3 seconds until the job is final.

## Run it locally

```
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

export APR_DATA_DIR=./data          # Windows PowerShell: $env:APR_DATA_DIR="./data"
export APR_COOKIE_SECURE=false      # only for local http; keep true behind https
python -m uvicorn --factory apr.entrypoints.api:build_app --port 8000
python -m apr.entrypoints.worker    # second terminal, same variables
```

Open http://localhost:8000. The database files are created on first start.

| Variable | Default | Meaning |
|---|---|---|
| `APR_DATA_DIR` | `./data` | databases and workspaces |
| `APR_COOKIE_SECURE` | `true` | send the cookie only over HTTPS |
| `APR_MAX_UPLOAD_MB` | `20` | archive size |
| `APR_MAX_FILES` | `5000` | files per archive |
| `APR_MAX_UNPACKED_MB` | `200` | per file and total once unpacked |
| `APR_SESSION_HOURS` | `8` | session lifetime |

## Tests

```
pytest                  # everything
pytest tests/api        # HTTP layer, security, worker + orchestrator integration
```

## Security limits

There is no sandbox yet. Unpacking a project into its own folder does not make running it safe, so nothing is run. The login limiter and sessions are stored in SQLite and are meant for a single server. The SQLite stores are for development.
