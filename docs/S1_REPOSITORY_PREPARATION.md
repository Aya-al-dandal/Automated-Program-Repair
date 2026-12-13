# S1 - Repository Input and Preparation

**Owner:** Rawaa. **Branch:** `feature/rawaa`.
**Code:** `src/apr/stages/s1_repository_preparation.py` (stage) and `src/apr/repository/intake.py` (inspection).
**Tests:** `tests/unit/stages/test_s1_repository_preparation.py` and `tests/unit/repository/test_intake.py`.

## What the stage does

S1 inspects a local Git checkout without executing or changing it, and publishes a repository manifest that later stages read instead of asking Git again.

## Input

| Input | Source |
|---|---|
| `StageContext` (`job_id`, `stage_id`, `iteration`) | The Orchestrator. S1 has no dependencies, so `inputs` is empty. |
| Checkout location | `repository_locator(job_id)`, a callable given to the constructor. It returns the path of a checkout that already exists. |
| `ArtefactStore` | Constructor. |
| `max_files` (10 000), `max_file_bytes` (2 000 000) | Constructor, optional. |

## Output

One artefact, written through the `ArtefactStore`:

| Field | Value |
|---|---|
| name | `repository_manifest.json` |
| media type | `application/json` |
| identity | job, stage and iteration of the context |
| input key for dependants | `S1.repository_manifest.json` |

Manifest fields: `schema_version` (1), `root`, `head_commit`, `is_dirty`, `files` (each with `path`, `size_bytes`, `sha256`), `file_count`, `python_file_count`, `total_size_bytes`.

The JSON is written with sorted keys and files sorted by path, so the same checkout always gives the same bytes. `StageResult.cost` is zero and `signal` is `None`.

## What is included

- Tracked files and untracked files that are not ignored.
- A tracked file deleted from the working tree is left out; `is_dirty` is then true.
- A dirty checkout is recorded, not rejected.

## Errors

| Situation | Exception |
|---|---|
| Directory missing, not a repository root, no HEAD, Git command fails | `PermanentStageError` |
| Symlink entry, path escaping the checkout, too many files, file too large | `PermanentStageError` |
| Locator raises or returns no usable path | `PermanentStageError` (a `StageError` from the locator is passed on unchanged) |
| Git times out (60 s) or cannot be started | `TransientStageError` |
| A file or the artefact store fails with `OSError` | `TransientStageError` |

## Safety

- Repository code is never imported or executed.
- Git runs with `core.fsmonitor=false`, because that setting can name a program inside an untrusted repository that `git status` would start.
- Git runs with `GIT_OPTIONAL_LOCKS=0`, so `git status` does not rewrite the index.

## Tools and libraries

Python standard library only (`subprocess`, `hashlib`, `json`, `pathlib`) and the `git` command. No new dependency was added to `pyproject.toml`.

## Compatibility with S2

`decode_manifest(bytes)` returns the `RepositoryInspection` that `apr.repository.structure.analyze_repository_structure` already takes. The test `test_manifest_is_a_valid_input_for_s2` builds an S2 `StageContext` from the S1 output and runs the analysis on it.

The manifest stores the absolute checkout path in `root`. S2 therefore needs the same checkout at the same path.

## Open points for the team (not changed here)

1. **Job input.** The shared contracts do not define which input a job carries, so S1 cannot learn the repository location from `StageContext`. The `repository_locator` callable is a local workaround; whoever wires the stages must supply it.
2. **Fetching.** Cloning from a remote and checking out the base commit are assigned to the Docker sandbox in the guidelines. S1 only prepares a checkout that already exists.
3. **Shared checkout path.** If stages run on different machines, the absolute `root` in the manifest is not enough. This needs a team decision.

## Running the tests

```powershell
python -m pip install -e ".[dev]"
python -m pytest tests/unit/repository tests/unit/stages -q
```

The tests need no Docker, network, RabbitMQ or Celery. One test uses the real `git` command and is skipped when Git is not installed.
