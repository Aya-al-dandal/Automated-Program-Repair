# S4 - Test Discovery and Execution

**Owner:** Rawaa. **Branch:** `feature/rawaa`.
**Code:** `src/apr/stages/s4_test_execution.py` (stage), `src/apr/repository/suite_execution.py` (discovery, runner, result model).
**Tests:** `tests/unit/stages/test_s4_test_execution.py`.

There was no earlier S4 code on the branch; the stage is new.

## What the stage does

S4 lists the existing tests of the checkout described by S1, runs them once with pytest and publishes every test case with its outcome and the overall status of the run.

## Input

| Input | Source |
|---|---|
| `S1.repository_manifest.json` | `StageContext.inputs` |
| `ArtefactStore`, `runner` (optional), `timeout_seconds` (default 600) | Constructor |

S4 depends only on S1 in the default pipeline.

## Output

One artefact `test_execution.json` (`application/json`), input key for dependants `S4.test_execution.json`, read with `decode_execution`.

| Field | Content |
|---|---|
| `schema_version` | 1 |
| `repository_head` | HEAD commit of the checkout |
| `status` | `passed`, `failed`, `no_tests`, `error` or `timeout` |
| `exit_code`, `timed_out`, `duration_seconds`, `command` | Facts about the run; `exit_code` is null after a timeout |
| `discovered` | Tests found by reading the test files: `path`, `name`, `line` |
| `tests` | Executed test cases: `classname`, `name`, `outcome` (`passed` / `failed` / `error` / `skipped`), `duration_seconds`, `message` |
| `counts`, `discovered_count` | Totals per outcome |
| `output_tail`, `detail` | End of the pytest output and a short explanation of the status |

### Status

| Status | Meaning |
|---|---|
| `passed` | pytest exit code 0 |
| `failed` | pytest exit code 1 with a report: at least one test failed or had an error |
| `no_tests` | No test file in the manifest (nothing is run), or pytest collected nothing (exit code 5) |
| `timeout` | The run passed the time limit and was killed |
| `error` | The run gave no usable result (for example a collection error, exit code 2, or an unreadable report) |

All five are results: the stage succeeds. `duration_seconds` changes between runs, so the artefact is not byte-identical when the tests are run again.

## Discovery

Static, with the default pytest naming rules: files `test_*.py` and `*_test.py`, functions `test*`, methods `test*` of classes `Test*` without `__init__`. Test files are parsed, never imported. A parametrised test is listed once but executed once per parameter, so `discovered_count` and `counts.total` can differ.

## Execution and isolation

Tests are run through the `SuiteRunner` protocol, which is the boundary to the sandbox. The default `SubprocessPytestRunner`:

- copies only the files listed in the manifest (after checking their SHA-256) to a temporary directory, so the checkout is never changed and unlisted files are not visible;
- runs `python -m pytest` in a child process with a reduced environment (no variables of the parent except `PATH` and locale; private `HOME` and `TMPDIR`);
- kills the whole process group at the time limit;
- reads outcomes from the JUnit report written by pytest; a report with a document type declaration is rejected.

**Limit.** This is process isolation, not a security sandbox: the network and the file system outside the copy are not restricted. The development guidelines require Docker for executing repository code. Until the shared sandbox exists, S4 must be given a runner that executes inside it before untrusted repositories are processed.

## Errors

| Situation | Exception |
|---|---|
| Manifest missing, invalid, not in the store, or rejected by the store | `PermanentStageError` |
| A listed file is gone or no longer matches its SHA-256 | `PermanentStageError` |
| The runner returns something that is not a `RunOutput` | `PermanentStageError` |
| The run cannot be started or the store fails with `OSError` | `TransientStageError` |

## Open points for the team (not changed here)

1. **Docker sandbox.** No shared sandbox interface exists yet; `SuiteRunner` is the place to connect it.
2. **Dependencies of the inspected repository.** The runner uses the Python environment it runs in; it does not install the requirements of the repository. That belongs to the sandbox image.
3. **pytest at runtime.** pytest is a development dependency of this project, but S4 needs it wherever the stage runs.
4. **Test framework.** Only pytest is supported (it also runs `unittest` test cases).

## Running the tests

```powershell
python -m pytest tests/unit/repository tests/unit/stages -q
```
