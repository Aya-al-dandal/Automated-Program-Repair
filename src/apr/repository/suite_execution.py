"""Discovery and execution of the existing tests of an inspected checkout (S4).

Discovery is static: test files are parsed, never imported.

Execution goes through the SuiteRunner protocol, which is the boundary to
the sandbox. SubprocessPytestRunner is the implementation in this module.
It runs pytest in a separate process on a private copy of the inspected
files, with a reduced environment and a time limit. It protects the
checkout and the secrets of the parent process, but it is not a security
sandbox: it does not restrict the network or the file system. Untrusted
repositories need a runner that executes inside the Docker sandbox.
"""
from __future__ import annotations

import ast
import math
import os
import signal
import site
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ElementTree
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Protocol, runtime_checkable

from apr.contracts.errors import TransientStageError
from apr.repository.intake import RepositoryInspection
from apr.repository.static_analysis import _checkout_root, _read_verified

OUTCOMES = ("passed", "failed", "error", "skipped")
STATUSES = ("passed", "failed", "no_tests", "error", "timeout")
MAX_REPORT_BYTES = 50_000_000
MAX_MESSAGE_CHARS = 2_000
REPORT_PLACEHOLDER = "--junitxml=<report>"

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _is_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


@dataclass(frozen=True)
class DiscoveredTest:
    """A test found by reading a test file."""
    path: str
    name: str
    line: int


@dataclass(frozen=True)
class CaseResult:
    """The outcome of one executed test case."""
    classname: str
    name: str
    outcome: str
    duration_seconds: float = 0.0
    message: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.classname, str) or not isinstance(self.name, str):
            raise ValueError("classname and name must be strings")
        if self.outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of {OUTCOMES}")
        if not _is_number(self.duration_seconds) or self.duration_seconds < 0:
            raise ValueError("duration_seconds must be a non-negative number")
        if self.message is not None and not isinstance(self.message, str):
            raise ValueError("message must be a string or None")


@dataclass(frozen=True)
class RunOutput:
    """What a SuiteRunner returns after one run.

    exit_code is None when the run was stopped at the time limit.
    junit_xml is the JUnit report written by pytest, or None when there is none.
    """
    exit_code: int | None
    timed_out: bool
    duration_seconds: float
    junit_xml: bytes | None = None
    output_tail: str = ""
    command: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.timed_out, bool):
            raise ValueError("timed_out must be a boolean")
        if self.exit_code is not None and (
            not isinstance(self.exit_code, int) or isinstance(self.exit_code, bool)
        ):
            raise ValueError("exit_code must be an integer or None")
        if self.exit_code is None and not self.timed_out:
            raise ValueError("a run that did not time out must have an exit code")
        if not _is_number(self.duration_seconds) or self.duration_seconds < 0:
            raise ValueError("duration_seconds must be a non-negative number")
        if self.junit_xml is not None and not isinstance(self.junit_xml, bytes):
            raise ValueError("junit_xml must be bytes or None")
        if not isinstance(self.output_tail, str):
            raise ValueError("output_tail must be a string")
        object.__setattr__(self, "command", tuple(self.command))
        if not all(isinstance(item, str) for item in self.command):
            raise ValueError("command must contain only strings")


@runtime_checkable
class SuiteRunner(Protocol):
    """Runs the tests of an inspected checkout. This is the sandbox boundary."""

    def run(
        self, inspection: RepositoryInspection, *, timeout_seconds: float
    ) -> RunOutput:
        ...


@dataclass(frozen=True)
class SuiteExecution:
    """Discovered tests and the result of running them."""
    repository_head: str
    status: str
    exit_code: int | None
    timed_out: bool
    duration_seconds: float
    command: tuple[str, ...]
    discovered: tuple[DiscoveredTest, ...]
    tests: tuple[CaseResult, ...]
    output_tail: str = ""
    detail: str = ""

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}")

    def counts(self) -> dict[str, int]:
        """Return the number of test cases per outcome and in total."""
        result = {outcome: 0 for outcome in OUTCOMES}
        for case in self.tests:
            result[case.outcome] += 1
        result["total"] = len(self.tests)
        return result

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dictionary."""
        return {
            "repository_head": self.repository_head,
            "status": self.status,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_seconds": self.duration_seconds,
            "command": list(self.command),
            "discovered": [asdict(item) for item in self.discovered],
            "tests": [asdict(item) for item in self.tests],
            "output_tail": self.output_tail,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SuiteExecution:
        """Rebuild a SuiteExecution from a dictionary."""
        if not isinstance(data, dict):
            raise TypeError("execution data must be a dictionary")
        head = data["repository_head"]
        if not isinstance(head, str) or not head:
            raise ValueError("repository_head must be a non-empty string")
        exit_code, timed_out = data["exit_code"], data["timed_out"]
        if exit_code is not None and (
            not isinstance(exit_code, int) or isinstance(exit_code, bool)
        ):
            raise ValueError("exit_code must be an integer or None")
        if not isinstance(timed_out, bool):
            raise ValueError("timed_out must be a boolean")
        duration = data["duration_seconds"]
        if not _is_number(duration) or duration < 0:
            raise ValueError("duration_seconds must be a non-negative number")
        command = data["command"]
        if not isinstance(command, list) or not all(isinstance(x, str) for x in command):
            raise ValueError("command must be a list of strings")
        for name in ("status", "output_tail", "detail"):
            if not isinstance(data[name], str):
                raise ValueError(f"{name} must be a string")

        def items(name: str) -> list[dict]:
            value = data[name]
            if not isinstance(value, list) or not all(isinstance(x, dict) for x in value):
                raise ValueError(f"{name} must be a list of objects")
            return value

        discovered = []
        for item in items("discovered"):
            path, test_name, line = item["path"], item["name"], item["line"]
            if not isinstance(path, str) or not isinstance(test_name, str):
                raise ValueError("discovered path and name must be strings")
            if not isinstance(line, int) or isinstance(line, bool):
                raise ValueError("discovered line must be an integer")
            discovered.append(DiscoveredTest(path, test_name, line))

        tests = [
            CaseResult(
                classname=item["classname"],
                name=item["name"],
                outcome=item["outcome"],
                duration_seconds=item.get("duration_seconds", 0.0),
                message=item.get("message"),
            )
            for item in items("tests")
        ]

        return cls(
            repository_head=head,
            status=data["status"],
            exit_code=exit_code,
            timed_out=timed_out,
            duration_seconds=float(duration),
            command=tuple(command),
            discovered=tuple(discovered),
            tests=tuple(tests),
            output_tail=data["output_tail"],
            detail=data["detail"],
        )


def is_test_file(path: str) -> bool:
    """Return True for the file names pytest collects by default."""
    name = PurePosixPath(path).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def discover_tests(inspection: RepositoryInspection) -> tuple[DiscoveredTest, ...]:
    """List test functions and methods by parsing the test files.

    Follows the default pytest naming rules. A parametrised test counts once,
    and a file that cannot be parsed contributes nothing.
    """
    root = _checkout_root(inspection)
    found: list[DiscoveredTest] = []
    for item in inspection.python_files:
        if not is_test_file(item.path):
            continue
        try:
            tree = ast.parse(_read_verified(root, item), filename=item.path)
        except (SyntaxError, ValueError, RecursionError):
            continue
        for node in tree.body:
            if isinstance(node, _FUNCTIONS) and node.name.startswith("test"):
                found.append(DiscoveredTest(item.path, node.name, node.lineno))
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                methods = [child for child in node.body if isinstance(child, _FUNCTIONS)]
                if any(method.name == "__init__" for method in methods):
                    continue
                for method in methods:
                    if method.name.startswith("test"):
                        found.append(DiscoveredTest(
                            item.path, f"{node.name}.{method.name}", method.lineno
                        ))
    return tuple(sorted(found, key=lambda x: (x.path, x.line, x.name)))


def parse_junit_xml(content: bytes) -> tuple[CaseResult, ...]:
    """Read the test cases of a JUnit report. Raises ValueError when it is unusable."""
    if not isinstance(content, bytes):
        raise TypeError("content must be bytes")
    if len(content) > MAX_REPORT_BYTES:
        raise ValueError("test report is too large")
    # The report comes from a process that ran untrusted code.
    if b"<!DOCTYPE" in content or b"<!ENTITY" in content:
        raise ValueError("test report must not declare a document type")
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError as exc:
        raise ValueError(f"test report is not valid XML: {exc}") from exc
    results: list[CaseResult] = []
    for case in root.iter("testcase"):
        outcome, message = "passed", None
        for tag, value in (("failure", "failed"), ("error", "error"), ("skipped", "skipped")):
            child = case.find(tag)
            if child is not None:
                text = (child.get("message") or child.text or "").strip()
                outcome, message = value, text[:MAX_MESSAGE_CHARS] or None
                break
        try:
            duration = float(case.get("time") or 0)
        except ValueError:
            duration = 0.0
        if not math.isfinite(duration) or duration < 0:
            duration = 0.0
        results.append(CaseResult(
            case.get("classname") or "", case.get("name") or "", outcome, duration, message
        ))
    return tuple(results)


def build_execution(
    inspection: RepositoryInspection,
    discovered: Sequence[DiscoveredTest],
    output: RunOutput | None,
) -> SuiteExecution:
    """Combine discovery and a run into the S4 result.

    output is None when nothing was run because no test file was found.
    Failing tests, a timeout and a broken test run are results, not errors.
    """
    if not isinstance(inspection, RepositoryInspection):
        raise TypeError("inspection must be a RepositoryInspection")
    if output is not None and not isinstance(output, RunOutput):
        raise TypeError("output must be a RunOutput or None")
    discovered = tuple(discovered)
    if output is None:
        return SuiteExecution(
            repository_head=inspection.head_commit, status="no_tests", exit_code=None,
            timed_out=False, duration_seconds=0.0, command=(), discovered=discovered,
            tests=(), detail="No test file was found; nothing was run",
        )
    tests: tuple[CaseResult, ...] = ()
    detail = ""
    if output.timed_out:
        status = "timeout"
        detail = "The test run exceeded the time limit and was stopped"
    else:
        if output.junit_xml is not None:
            try:
                tests = parse_junit_xml(output.junit_xml)
            except ValueError as exc:
                detail = str(exc)
        code = output.exit_code
        if detail:
            status = "error"
        elif code == 0:
            status = "passed"
        elif code == 1 and output.junit_xml is not None:
            status = "failed"
        elif code == 5:
            status = "no_tests"
            detail = "pytest collected no tests"
        else:
            status = "error"
            detail = f"pytest ended with exit code {code} without a usable result"
    return SuiteExecution(
        repository_head=inspection.head_commit, status=status, exit_code=output.exit_code,
        timed_out=output.timed_out, duration_seconds=round(output.duration_seconds, 3),
        command=output.command, discovered=discovered, tests=tests,
        output_tail=output.output_tail, detail=detail,
    )


def _stop(process: subprocess.Popen) -> None:
    """Kill the process and, where possible, everything it started."""
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


class SubprocessPytestRunner:
    """Runs pytest in a child process on a private copy of the inspected files."""

    def __init__(
        self,
        *,
        python: str | None = None,
        extra_arguments: Sequence[str] = (),
        max_output_chars: int = 20_000,
    ) -> None:
        if python is not None and (not isinstance(python, str) or not python):
            raise ValueError("python must be a non-empty string or None")
        if isinstance(extra_arguments, (str, bytes)) or not all(
            isinstance(item, str) for item in extra_arguments
        ):
            raise TypeError("extra_arguments must be a sequence of strings")
        if (
            not isinstance(max_output_chars, int)
            or isinstance(max_output_chars, bool)
            or max_output_chars < 0
        ):
            raise ValueError("max_output_chars must be a non-negative integer")
        self._python = python or sys.executable
        self._extra_arguments = tuple(extra_arguments)
        self._max_output_chars = max_output_chars

    def run(
        self, inspection: RepositoryInspection, *, timeout_seconds: float
    ) -> RunOutput:
        if not _is_number(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be a positive number")
        root = _checkout_root(inspection)
        try:
            with tempfile.TemporaryDirectory(prefix="apr-s4-") as workspace_text:
                return self._run_in(Path(workspace_text), root, inspection, timeout_seconds)
        except OSError as exc:
            raise TransientStageError(f"Could not run the tests: {exc}") from exc

    def _run_in(
        self,
        workspace: Path,
        root: Path,
        inspection: RepositoryInspection,
        timeout_seconds: float,
    ) -> RunOutput:
        copy = workspace / "checkout"
        copy.mkdir()
        for name in ("home", "tmp"):
            (workspace / name).mkdir()
        for item in inspection.files:
            target = copy / item.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(_read_verified(root, item))

        report = workspace / "junit.xml"
        log = workspace / "output.log"
        options = (
            "-m", "pytest", "-q", "--color=no", "-p", "no:cacheprovider",
            "--rootdir", ".", "-o", "junit_family=xunit2",
        )
        command = (self._python, *options, f"--junitxml={report}", *self._extra_arguments)
        shown = (self._python, *options, REPORT_PLACEHOLDER, *self._extra_arguments)

        started = time.monotonic()
        timed_out = False
        with log.open("wb") as stream:
            process = subprocess.Popen(
                command, cwd=copy, env=self._environment(workspace, copy),
                stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                start_new_session=os.name == "posix",
            )
            try:
                exit_code: int | None = process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out, exit_code = True, None
                _stop(process)
        duration = time.monotonic() - started

        junit = None
        if not timed_out and report.is_file() and report.stat().st_size <= MAX_REPORT_BYTES:
            junit = report.read_bytes()
        text = log.read_bytes().decode("utf-8", errors="replace")
        tail = text[-self._max_output_chars:] if self._max_output_chars else ""
        return RunOutput(
            exit_code=exit_code, timed_out=timed_out, duration_seconds=duration,
            junit_xml=junit, output_tail=tail, command=shown,
        )

    @staticmethod
    def _environment(workspace: Path, copy: Path) -> dict[str, str]:
        """A small environment: nothing of the parent except what Python needs."""
        environment = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(workspace / "home"),
            "TMPDIR": str(workspace / "tmp"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONHASHSEED": "0",
            "PYTHONIOENCODING": "utf-8",
        }
        # HOME is private, so Python is pointed at the real per-user packages.
        user_base = site.getuserbase()
        if user_base:
            environment["PYTHONUSERBASE"] = user_base
        for name in ("SYSTEMROOT", "LANG", "LC_ALL"):
            if name in os.environ:
                environment[name] = os.environ[name]
        paths = [str(copy)]
        if (copy / "src").is_dir():
            paths.append(str(copy / "src"))
        environment["PYTHONPATH"] = os.pathsep.join(paths)
        return environment
