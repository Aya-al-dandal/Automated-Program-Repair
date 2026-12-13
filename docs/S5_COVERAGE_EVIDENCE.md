# S5 - Coverage and Execution Evidence Collection

**Owner:** Rawaa. **Branch:** `feature/rawaa`.
**Code:** `src/apr/stages/s5_coverage_evidence.py` (stage), `src/apr/repository/coverage_evidence.py` (evidence model).
**Tests:** `tests/unit/stages/test_s5_coverage_evidence.py` (includes the S1-S5 data-flow test).

There was no earlier S5 code on the branch; the stage is new.

## What the stage does

The project report defines S5 as: input S4, output "coverage and execution traces per test; failing-test evidence", no sandbox. S5 therefore executes nothing. It turns the test execution of S4 into evidence for S8 and the later stages.

## Input

| Input | Source |
|---|---|
| `S4.test_execution.json` | `StageContext.inputs` |
| `ArtefactStore` | Constructor |

## Output

One artefact `coverage_evidence.json` (`application/json`), input key for dependants `S5.coverage_evidence.json`, read with `decode_coverage_evidence`.

| Field | Content |
|---|---|
| `schema_version` | 1 |
| `repository_head` | HEAD commit of the checkout |
| `suite_status` | Status of the S4 run (`passed`, `failed`, `no_tests`, `error`, `timeout`) |
| `coverage_available` | False when S4 delivered no per-test coverage |
| `tests` | Per executed test: `classname`, `name`, `outcome`, `test_id` (pytest node id, null when no coverage matched), `message`, `locations`, `covered` (path to executed lines) |
| `failing_tests` | Index of the tests with outcome `failed` or `error` |
| `spectrum` | For every line executed by at least one failing test: `path`, `line`, `failed`, `passed` (number of failing and passing tests that executed it) |
| `counts` | `tests`, `failing`, `passing`, `with_coverage` |

`locations` are the `path:line` entries of the pytest failure report that lie inside the checkout, in report order; the last one is where the error was raised.

The spectrum holds counts only. Ranking suspicious lines from them (for example Ochiai) is left to bug localisation. Together with `counts.failing` and `counts.passing` the counts are enough for the usual formulas.

The output is the same for the same S4 artefact.

## Change to S4 that S5 required

The verification of S1-S4 showed that the S4 artefact had no coverage, although the report says S4 produces "one execution result under coverage" and S5 has no other input. S4 now also records:

- `coverage`: per test (pytest node id) the executed lines of every listed file;
- `details` on each failed test case: the end of the pytest failure report.

Coverage is collected by a small pytest plugin that S4 writes into the temporary workspace of the run. It uses `sys.settrace` from the standard library, so neither this project nor the inspected repository needs a coverage package. Lines executed while a module is imported during collection belong to no test and are not recorded.

## Errors

| Situation | Exception |
|---|---|
| S4 artefact missing, invalid, not in the store, or rejected by the store | `PermanentStageError` |
| Store read or write fails with `OSError` | `TransientStageError` |

A run without tests, without coverage or stopped at the time limit is not an error: the evidence is valid and possibly empty.

## Verified data flow S1 to S5

`test_full_chain_from_s1_to_s5_on_a_repository_with_a_defect` runs the five real stages on a small repository with a division defect, using the filesystem artefact store, and checks that:

- every stage receives exactly the outputs of the dependencies declared in the default pipeline;
- all five artefacts carry the same HEAD commit;
- S5 names the failing test, the defective line (`calc.py:6`) as failure location, as executed line of the failing test and in the spectrum;
- every path in the S5 evidence is a file of the S1 manifest.

## Open points for the team (not changed here)

1. **Tracing and coverage tools.** A test suite that installs its own trace function (for example through `pytest-cov` in its configuration) can disturb the S4 plugin; coverage is then missing or partial and `coverage_available` shows it.
2. **Timeout.** A run stopped at the time limit delivers no coverage.
3. **Consumers.** S8 and S17 read these artefacts; their owners should confirm the field names before they build on them.

## Running the tests

```powershell
python -m pytest tests/unit/repository tests/unit/stages -q
```
