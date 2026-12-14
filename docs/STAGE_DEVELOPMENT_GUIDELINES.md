# Stage Development Guidelines

**Document status:** Draft for team review
**Verified code baseline:** `feature/orchestration` — commit `1f4a8cf` (2026-11-27)
**Code scope inspected:** `src/apr/contracts/` and `tests/unit/contracts/`

> This document is a shared development guide, not a substitute for the project report or the contracts implemented in code. Rules are labelled so that contributors can distinguish current behaviour from decisions that stages must follow and contracts that have not been designed yet.

## 0. How to read this document

Every rule uses one of these labels:

| Label | Meaning |
|---|---|
| **Implemented** | Exists in the referenced code baseline and is covered by tests. |
| **Required** | A rule contributors must follow now. It comes from the project design/report or an approved team decision, but may not yet be enforced by code. |
| **Planned** | A contract or capability that does not exist in code yet. Its final shape is not settled; do not code against an assumed API. |
| **Open** | A decision that the team still needs to make. Do not silently choose a permanent project-wide convention. |

Do not describe a Planned capability as implemented. Where the code and an earlier design note differ, the current code is authoritative for what actually runs; the team should then review and update the design documentation deliberately.

## 1. Purpose and scope

This document guides contributors implementing the internal pipeline stages (S1–S18.1). It explains:

- what the current shared contracts provide;
- the rules stage implementations must follow;
- what has not yet been implemented and must not be assumed.

It does **not** specify the internal implementation of the Orchestrator, job store, Celery, RabbitMQ, or Docker sandbox.

**Required:** A stage performs its own assigned work and returns its outcome through its agreed interface. It must not decide which stage runs next or directly invoke another pipeline stage.

The project design describes two bounded feedback loops:

- Evidence loop: S12 → S9.
- Repair loop: S17 → S15.

The report currently describes a maximum of three iterations for each loop. The Orchestrator, not an individual stage, owns loop control. Before treating the exact cap and stage numbering as final implementation constants, verify them against the latest approved report/pipeline specification.

## 2. Current code baseline

**Implemented** under `src/apr/contracts/`:

| Module | Current contents |
|---|---|
| `ids.py` | `JobId` and `StageId`, both plain `str` type aliases. They do not perform runtime validation. |
| `errors.py` | `StageError`, `TransientStageError`, and `PermanentStageError`. |
| `jobs.py` | `JobState`, `Verdict`, and `JobStatus`. |
| `artefacts.py` | `ArtefactRef`. |

The following are **Planned**, not implemented in the inspected baseline:

- a formal Stage interface;
- stage input/context and stage result schemas;
- cost reporting and stage signals;
- an artefact-store interface;
- a pipeline specification file and its loader;
- Orchestrator implementation and execution wiring.

The packages `entrypoints`, `infrastructure`, `jobs`, `orchestration`, `stages`, and `workers` contain package initializers only in the inspected baseline. Do not infer functionality from the existence of these directories.

## 3. Stage inputs and outputs

**Planned:** There is not yet a formal Stage interface or shared input/output schema in the inspected code. Therefore, contributors must not invent a shared result class, context object, signal type, or method signature and assume that other stages already use it.

Until the interface is agreed:

- **Required:** Implement stage logic as ordinary Python functions or small components that receive explicit arguments.
- **Required:** Keep stage logic separate from orchestration decisions and infrastructure details.
- **Required (project design):** A stage may consume only information made available to it for the same job by the defined pipeline flow. It must not access benchmark gold data. Gold data is reserved for external evaluation at S18.2.
- **Required (project design):** S7 history analysis must respect the approved base-commit and report-date boundary to avoid information leakage.

**Open:** The exact input schema, output schema, cost-reporting format, and mechanism for passing artefact references must be designed and reviewed by all stage authors before stages depend on them.

## 4. Artefact references

**Implemented:** `ArtefactRef` in `src/apr/contracts/artefacts.py` is a frozen dataclass with six required fields and no defaults:

| Field | Type | Validation in current code |
|---|---|---|
| `job_id` | `str` | Must be non-empty. |
| `stage_id` | `str` | Must be non-empty. |
| `name` | `str` | Must be non-empty. |
| `iteration` | `int` | Must be an integer, must not be `bool`, and must be ≥ 0. |
| `uri` | `str` | Must be non-empty. |
| `media_type` | `str` | Must be non-empty. |

The current implementation raises `TypeError` for invalid string fields and `ValueError` for an invalid `iteration`.

Additional properties of the current implementation:

- Instances are immutable.
- `ArtefactRef` is a reference to content, not the content itself.
- The documented logical identity is `job_id`, `stage_id`, `name`, and `iteration`.
- Dataclass equality and hashing use all six fields, including `uri` and `media_type`. Therefore, do **not** use object equality (`==`) as a test of the four-field logical identity.

The current class does **not**:

- validate URI syntax, URI scheme, path safety, or whether a URI belongs to a job directory;
- store, retrieve, or serialize artefact content;
- provide `to_dict()` or `from_dict()`;
- define the allowed `media_type` values;
- define who assigns the URI;
- enforce an iteration convention for stages outside feedback loops.

**Required (approved team decision):** An artefact is logically addressed by job, stage, name, and iteration. Retrying the same stage execution is not, by itself, a new logical iteration. An attempt number is tracked separately as metadata.

**Planned:** Write-once artefact behaviour and the storage interface through which stages publish and retrieve artefacts.

## 5. Error handling

**Implemented** in `src/apr/contracts/errors.py`:

- `StageError` is the base exception class. Its default `kind` is `"permanent"`, it stores a `message`, and `to_dict()` returns the `type`, `kind`, and `message`.
- `TransientStageError` has `kind == "transient"`.
- `PermanentStageError` has `kind == "permanent"`.

**Required (approved team decision):**

1. A stage reports a technical failure by raising an exception; it must not return a normal result that represents a technical failure.
2. Raise `TransientStageError` only when retrying the same operation may succeed (for example, a timeout, rate limit, or temporary service failure).
3. Raise `PermanentStageError` when repeating the same operation cannot reasonably help (for example, invalid input or a confirmed missing repository).
4. Do not raise `StageError` directly. Raise one of its specific subclasses.
5. Until the Orchestrator defines its handling policy, do not assume that retries are already implemented. The approved design classifies an otherwise unclassified exception as permanent.
6. A repair verdict such as `REJECTED` is not a technical exception. It is a valid pipeline outcome; it must not be confused with a failed job.

**Planned:** Orchestrator logic that interprets error kinds, retry limits, retry delays, and final job-state transitions. The exception classes alone do not implement retry behaviour.

**Implementation note:** `message` is not type-checked by the current class. Contributors should pass a string.

## 6. Job states and verdicts

**Implemented** in `src/apr/contracts/jobs.py`:

- `JobState`: `PENDING`, `RUNNING`, `COMPLETED`, `FAILED`.
- `JobState.is_final` is true for `COMPLETED` and `FAILED`.
- `Verdict`: `PLAUSIBLE`, `REJECTED`, `NEEDS_REVIEW`.
- `JobStatus` is frozen and validates the consistency of its fields.

Current `JobStatus` consistency rules:

| State | Verdict | Error |
|---|---|---|
| `PENDING` | Must be absent | Must be absent |
| `RUNNING` | Must be absent | Must be absent |
| `COMPLETED` | Required | Must be absent |
| `FAILED` | Must be absent | Required |

The current implementation also validates the relevant field types, copies the error mapping into a read-only view, and provides `to_dict()` and `from_dict()`. `from_dict()` raises `ValueError` for an unknown state.

**Required:** Stage authors must not update the job record directly. Job-state transitions belong to the execution backbone/Orchestrator.

**Implemented:** The final stage (S18.1) returns its decision in `StageResult.verdict` (a `Verdict`). Every other stage must leave `verdict` as `None`. When the Orchestrator is configured with `verdict_stage_id` (which must be the last stage in the execution order), it checks this rule and, after recording the stage as completed, calls `JobStore.complete(..., verdict=...)`. A stage that breaks the rule (the final stage with no verdict, or another stage with one) fails the job as a permanent error. `PLAUSIBLE`, `REJECTED` and `NEEDS_REVIEW` all end the job as `COMPLETED`.

**Open:** If the process stops between recording the last stage and `complete()`, recovery is not yet designed (checkpoints and resume are a later step).

## 7. Signals, loops, and feedback

**Planned:** No shared signal type is present in the inspected code.

**Required:** A stage must not implement a feedback loop by directly calling an earlier stage. If another stage needs to run again, the stage must express the outcome through the agreed output/signal contract; the Orchestrator will decide whether and how to schedule the next step.

**Required (project design):** Loop wiring and iteration limits belong to the Orchestrator, not to stage implementations.

**Open:** The final signal schema, reason codes, and any stop conditions beyond the documented loop cap must be agreed when the signal contract is designed.

## 8. Idempotency and re-execution

**Required (project design):** Task delivery is at least once. A stage may therefore be started more than once for the same job and inputs.

Stage implementations must be safe to re-run:

- avoid unguarded external side effects;
- do not assume that a previous attempt completed successfully;
- do not depend on hidden process-local state left by an earlier attempt;
- read prior outputs only through the agreed contracts;
- use stable job/stage/iteration identity when publishing outputs, subject to the final artefact-store contract.

**Planned:** Leases, fencing tokens, checkpoints, and recovery/resume behaviour. The policy for partial outputs left by a crashed attempt remains **Open** until checkpoint behaviour is designed.

## 9. Sandbox and external effects

**Required (project design):** The report assigns repository fetching or code execution for S1, S4, S14, S16, and S17 to the Docker sandbox. S18.2 is external evaluation. Confirm this stage list against the latest approved report before treating it as final.

**Required:** Stage code must not assume Windows-specific paths. The target sandbox environment is Linux.

**Development note:** The current development environment may run on Windows without Docker. Keep sandbox access behind a narrow boundary so that unit tests can replace it with a fake. Do not claim sandbox-dependent behaviour has been tested end to end unless it has actually been run in the target environment.

## 10. Testing a stage

**Implemented:** The project uses `pytest`. The configured test directory is `tests/`, and the standard command is:

```powershell
python -m pytest
```

The project uses a `src/` package layout. Install the project with its development dependencies, or configure the source path, before running tests:

```powershell
python -m pip install -e ".[dev]"
python -m pytest
```

**Required:**

- Put test fakes and test-only helpers under `tests/`; do not put placeholder or dummy implementations in `src/`.
- A stage's unit tests must not require RabbitMQ, Celery, a network connection, or Docker.
- Test both transient and permanent failure paths by asserting the exception types.
- Add tests for normal behaviour, boundary inputs, and failure behaviour.
- Run the relevant tests before committing changes.

**Test-result record:** Do not copy a Python/pytest version or a test count from an earlier run as if it were freshly verified. Record the actual environment and command output when reporting a test run. The original draft contained a Python/pytest version and test count that could not be reconciled confidently with the current development-machine environment; this version intentionally does not present that historical run as a current verification.

## 11. Known discrepancies and follow-up checks

1. **Artefact fields:** The implemented class has `uri` and `media_type` in addition to the four logical identity fields. The code is authoritative for the current constructor.
2. **Artefact validation exceptions:** Invalid string fields raise `TypeError`; invalid `iteration` values raise `ValueError`. This is the current tested behaviour. Changing it requires a deliberate contract change and updated tests.
3. **Stage failure signalling:** The approved design is that stages raise exceptions for technical failures and the Orchestrator updates job state. A repair verdict such as `REJECTED` is a normal completed outcome, not a technical failure.
4. **Report components not implemented:** The Stage interface, context/result contracts, signals, artefact store, pipeline specification/loader, and Orchestrator are not present in the inspected baseline.
5. **Packaging / README issue:** The current `pyproject.toml` may declare `readme = "README.md"`, while `README.md` is not tracked on this branch after its removal. This may cause package-build or metadata-generation problems from a clean checkout. It is a repository packaging issue, not a stage contract. **Open action:** the team must either add an appropriate README file or deliberately update the packaging configuration, then verify installation/build from a clean checkout. Do not assume this issue is fixed by this guidelines document.
6. **Stage names and sandbox assignment:** The exact full stage-name list and sandbox-stage assignments must be checked against the latest approved report before implementation. This document preserves them as provisional design references, not as independently re-verified facts.
7. **Environment verification:** Re-run the test suite using the project's stated minimum Python version (Python 3.11 or later) in the environment intended for development, and record the actual result. Do not treat a different machine's test result as proof for every contributor's environment.

## 12. Change process and collaboration rules

- The contracts under `src/apr/contracts/` are shared by all stage authors.
- Change a shared contract only through a reviewed pull request. Include the related tests and update this document and `docs/INTEGRATION_CONTRACTS.md` in the same change when that document exists/is maintained.
- A new, not-yet-implemented rule must be labelled **Planned**. It becomes **Implemented** only after the code exists and a passing test covers it.
- If this document disagrees with the actual code, check the branch and commit identified at the top. Correct the document or propose a reviewed code change; do not silently code against an assumed contract.
- Keep each stage's implementation and tests within its agreed ownership area. Coordinate changes that affect another stage's inputs, outputs, or shared contracts before merging.
- Do not commit `.venv/`, credentials, local environment files, generated caches, or other machine-specific artefacts.

## 13. Contributor checklist

Before submitting a stage implementation, confirm:

- [ ] I have checked which parts of this guide are Implemented, Required, Planned, or Open.
- [ ] My stage logic is separate from orchestration and infrastructure code.
- [ ] I have not invented or depended on an unapproved shared interface.
- [ ] I consume only the inputs permitted for this job and stage.
- [ ] I do not access benchmark gold data outside the approved evaluation stage.
- [ ] I use `ArtefactRef` only according to its current implemented fields and limitations.
- [ ] I raise the appropriate stage exception for technical failures.
- [ ] I do not confuse a repair verdict with a technical failure.
- [ ] My implementation is safe to re-run with the same inputs.
- [ ] External effects and sandbox access are isolated behind replaceable boundaries.
- [ ] My unit tests do not require RabbitMQ, Celery, network access, or Docker.
- [ ] I ran the relevant tests and recorded the actual result.
- [ ] I did not commit virtual environments, secrets, or generated files.

---

**Review note:** This is a draft for team review. Before treating report-derived stage numbering, loop limits, sandbox assignments, and leakage boundaries as final implementation requirements, compare them with the latest approved project report and record any approved changes here.
