"""S4 - Test Discovery and Execution.

The stage lists the existing tests of the checkout described by S1, runs
them once and publishes what happened: every test case with its outcome
(passed, failed, error or skipped) and the overall status of the run.

Input
-----
* StageContext.inputs["S1.repository_manifest.json"]

Output
------
One artefact named "test_execution.json" (application/json). A stage that
depends on S4 receives it under "S4.test_execution.json" and reads it with
decode_execution().

Results and errors
------------------
Failing tests, a run stopped at the time limit, a test suite that cannot
be collected and a repository without tests are results: the stage
succeeds and records them in "status". The stage raises only when it
cannot do its own work (missing or invalid input, changed files, store or
runner failures).

Execution
---------
Tests are run by a SuiteRunner. The default, SubprocessPytestRunner, uses
a child process, a private copy of the inspected files, a reduced
environment and a time limit. It is not a security sandbox; for untrusted
repositories pass a runner that executes inside the Docker sandbox.
"""

from __future__ import annotations

import json
import math

from apr.contracts.artefact_store import ArtefactStore
from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.contracts.stages import StageContext, StageResult
from apr.repository.suite_execution import (
    RunOutput,
    SubprocessPytestRunner,
    SuiteExecution,
    SuiteRunner,
    build_execution,
    discover_tests,
    is_test_file,
)
from apr.stages.s1_repository_preparation import MANIFEST_NAME, decode_manifest

MANIFEST_INPUT_KEY = f"S1.{MANIFEST_NAME}"
EXECUTION_NAME = "test_execution.json"
EXECUTION_MEDIA_TYPE = "application/json"
EXECUTION_SCHEMA_VERSION = 1
DEFAULT_TIMEOUT_SECONDS = 600.0


def encode_execution(execution: SuiteExecution) -> bytes:
    """Return the artefact bytes for a test execution."""
    if not isinstance(execution, SuiteExecution):
        raise TypeError("execution must be a SuiteExecution")

    document = {
        "schema_version": EXECUTION_SCHEMA_VERSION,
        **execution.to_dict(),
        "counts": execution.counts(),
        "discovered_count": len(execution.discovered),
    }

    return json.dumps(document, sort_keys=True, indent=2).encode("utf-8")


def decode_execution(content: bytes) -> SuiteExecution:
    """Rebuild a test execution from artefact bytes.

    Raises PermanentStageError when the content is not a valid document,
    because reading the same bytes again cannot help.
    """
    if not isinstance(content, (bytes, bytearray)):
        raise TypeError("content must be bytes")

    try:
        document = json.loads(bytes(content).decode("utf-8"))
    except ValueError as exc:
        raise PermanentStageError(
            f"Test execution is not valid JSON: {exc}"
        ) from exc

    if not isinstance(document, dict):
        raise PermanentStageError("Test execution must be a JSON object")

    version = document.get("schema_version")

    if version != EXECUTION_SCHEMA_VERSION:
        raise PermanentStageError(
            f"Unsupported test execution schema version: {version!r}"
        )

    try:
        return SuiteExecution.from_dict(document)
    except (KeyError, TypeError, ValueError) as exc:
        raise PermanentStageError(
            f"Test execution is malformed: {exc!r}"
        ) from exc


class TestExecutionStage:
    """Pipeline stage S4."""

    # The name starts with "Test"; this keeps pytest from collecting it.
    __test__ = False

    def __init__(
        self,
        *,
        artefact_store: ArtefactStore,
        runner: SuiteRunner | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if not isinstance(artefact_store, ArtefactStore):
            raise TypeError("artefact_store must implement ArtefactStore")

        if runner is None:
            runner = SubprocessPytestRunner()
        elif not isinstance(runner, SuiteRunner):
            raise TypeError("runner must implement SuiteRunner")

        if (
            not isinstance(timeout_seconds, (int, float))
            or isinstance(timeout_seconds, bool)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a positive number")

        self._artefact_store = artefact_store
        self._runner = runner
        self._timeout_seconds = float(timeout_seconds)

    def run(self, context: StageContext) -> StageResult:
        """Discover and run the tests of the checkout of the job."""
        if not isinstance(context, StageContext):
            raise TypeError("context must be a StageContext")

        inspection = decode_manifest(self._read_manifest(context))
        discovered = discover_tests(inspection)

        output: RunOutput | None = None

        if any(is_test_file(item.path) for item in inspection.python_files):
            output = self._runner.run(
                inspection, timeout_seconds=self._timeout_seconds
            )

            if not isinstance(output, RunOutput):
                raise PermanentStageError(
                    f"Runner {type(self._runner).__name__} returned an invalid result"
                )

        execution = build_execution(inspection, discovered, output)

        try:
            reference = self._artefact_store.write(
                job_id=context.job_id,
                stage_id=context.stage_id,
                name=EXECUTION_NAME,
                iteration=context.iteration,
                content=encode_execution(execution),
                media_type=EXECUTION_MEDIA_TYPE,
            )
        except OSError as exc:
            raise TransientStageError(
                f"Could not store the test execution: {exc}"
            ) from exc

        return StageResult(outputs=(reference,))

    def _read_manifest(self, context: StageContext) -> bytes:
        reference = context.inputs.get(MANIFEST_INPUT_KEY)

        if reference is None:
            raise PermanentStageError(
                f"Required input {MANIFEST_INPUT_KEY!r} is missing"
            )

        try:
            return self._artefact_store.read(reference)
        except FileNotFoundError as exc:
            raise PermanentStageError(
                f"Input {MANIFEST_INPUT_KEY!r} does not exist in the store"
            ) from exc
        except OSError as exc:
            raise TransientStageError(
                f"Could not read input {MANIFEST_INPUT_KEY!r}: {exc}"
            ) from exc
        except ValueError as exc:
            raise PermanentStageError(
                f"Input {MANIFEST_INPUT_KEY!r} was rejected by the store: {exc}"
            ) from exc
