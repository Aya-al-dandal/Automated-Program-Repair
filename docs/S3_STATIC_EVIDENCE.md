# S3 - Static Analysis and Initial Evidence

**Owner:** Rawaa. **Branch:** `feature/rawaa`.
**Code:** `src/apr/stages/s3_static_evidence.py` (stage), `src/apr/repository/static_analysis.py` (analysers), `src/apr/repository/evidence.py` (evidence model and parsers).
**Tests:** `tests/unit/stages/test_s3_static_evidence.py` and `tests/unit/repository/test_evidence.py`.

## What the stage does

S3 runs static analysers over the checkout described by S1, adds the failure report of the job when one is available, labels every finding with the enclosing symbol found by S2, and publishes the initial evidence. Repository code is never imported or executed.

## Input

| Input | Source |
|---|---|
| `S1.repository_manifest.json` | `StageContext.inputs` |
| `S2.repository_structure.json` | `StageContext.inputs` |
| Failure report (traceback text), optional | `failure_report_locator(job_id)` given to the constructor |
| `ArtefactStore`, `analyzers` (optional) | Constructor |

S3 depends on S1 and S2 in the default pipeline. The two inputs must describe the same checkout (same root and HEAD), otherwise the stage fails permanently.

## Output

One artefact `initial_evidence.json` (`application/json`), input key for dependants `S3.initial_evidence.json`, read with `decode_evidence`.

| Field | Content |
|---|---|
| `schema_version` | 1 |
| `repository_head` | HEAD commit of the checkout |
| `diagnostics` | `tool`, `rule`, `message`, `path`, `line`, `column` (one-based), `severity` (`error` / `warning` / `information`), `source`, `symbol` |
| `traceback_frames` | `path`, `line`, `function`, `source_line`, `symbol`; only frames inside the checkout |
| `exception` | Final `Type: message` line of the traceback, or null |
| `tools` | One entry per analyser: `name`, `status` (`ok` / `unavailable` / `failed`), `detail` |
| counts | `diagnostic_count`, `diagnostics_by_severity`, `traceback_frame_count` |

Diagnostics are de-duplicated and sorted, so the output is the same for the same checkout and tools.

## Analysers

The project has no runtime dependencies, so the choice is:

| Analyser | Default | Needs | What it reports |
|---|---|---|---|
| `BuiltinAnalyzer` (`apr-builtin`) | yes | standard library only | `syntax-error`, `unused-import`, `mutable-default`, `bare-except`, `none-comparison`, `redefinition`, `unreachable-code` |
| `RuffAnalyzer` | yes, when `ruff` is installed | the `ruff` program | Ruff default rules; run with `--isolated --no-cache --no-fix`, so the configuration of the inspected repository is ignored and nothing is written |
| `PyrightAnalyzer` | no (opt-in) | the `pyright` program | type errors; not a default because Pyright may need network access on first use |

A tool that is not installed, crashes, times out (120 s) or prints invalid JSON does not fail the stage. It is recorded under `tools`, so a consumer can see which tools contributed. Diagnostics of external tools are kept only for files listed in the S1 manifest.

Ruff was not added to `pyproject.toml` (a shared file). To use it, install it in the environment that runs S3.

## Errors

| Situation | Exception |
|---|---|
| Input missing, invalid, not in the store, or rejected by the store | `PermanentStageError` |
| Inputs describe different checkouts | `PermanentStageError` |
| A listed file is gone or no longer matches its SHA-256 | `PermanentStageError` |
| Failure-report locator raises or returns something that is not text | `PermanentStageError` (a `StageError` from the locator is passed on unchanged) |
| An analyser returns something that is not an `AnalysisResult` | `PermanentStageError` |
| Store or file read/write fails with `OSError` | `TransientStageError` |

## Changes to the existing evidence module

- Malformed tool output (non-object location, non-integer position, null range) now raises `PermanentStageError` instead of an unclassified exception.
- A Ruff syntax error (null code) becomes rule `syntax-error` with severity `error`; Ruff lint rules have severity `warning` (they were all `error`).
- Traceback frames of pseudo files such as `<stdin>` are left out; the source line is no longer taken from the next frame or from a caret line.
- New: `exception`, `tools`, `symbol`, duplicate removal, `to_dict` / `from_dict`.

## Open points for the team (not changed here)

1. **Failure report.** The shared contracts do not define which input a job carries (same point as the repository location in S1).
2. **Ruff as a project dependency.** Needs a team decision, because `pyproject.toml` is shared.
3. **Shared helpers.** S3 imports the codecs of S1 and S2 from their stage modules.

## Running the tests

```powershell
python -m pytest tests/unit/repository tests/unit/stages -q
```

The test of a real Ruff run is skipped when `ruff` is not installed.
