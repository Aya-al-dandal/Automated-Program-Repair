"""Coverage and execution evidence derived from the S4 test execution (S5).

Nothing is executed here. The module joins the test outcomes of S4 with
the lines every test executed and produces:

* per test: its outcome and the lines of the checkout it executed;
* failing-test evidence: message, the locations named in the failure
  report, and the lines the failing test executed;
* a line spectrum: for every line executed by at least one failing test,
  how many failing and how many passing tests executed it.

The spectrum holds counts only. Turning them into a ranking is the job of
bug localisation.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from apr.repository.suite_execution import OUTCOMES, STATUSES, SuiteExecution

FAILING_OUTCOMES = ("failed", "error")
MAX_LOCATIONS = 50

# pytest ends every traceback entry with "path.py:LINE: ..." at line start.
_LOCATION = re.compile(r"^(?P<path>[^\s:][^:\n]*\.py):(?P<line>\d{1,7}):", re.MULTILINE)


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _count(value: object, label: str, minimum: int = 0) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}")
    return value


def junit_identity(test_id: str) -> tuple[str, str]:
    """Return the (classname, name) pytest writes to its JUnit report for a node id.

    "tests/test_a.py::TestX::test_ok[1]" gives ("tests.test_a.TestX", "test_ok[1]").
    """
    if not isinstance(test_id, str):
        raise TypeError("test_id must be a string")
    address, bracket, parameters = test_id.partition("[")
    parts = [part for part in address.split("::") if part != "()"]
    module = parts[0]
    if module.endswith(".py"):
        module = module[:-3]
    parts[0] = module.replace("/", ".")
    return ".".join(parts[:-1]), parts[-1] + bracket + parameters


def parse_failure_locations(details: str | None) -> tuple[tuple[str, int], ...]:
    """Return the (path, line) locations inside the checkout named by a pytest failure report.

    Paths outside the checkout (absolute or starting with "..") are left out.
    The order of the report is kept: the last entry is where the error was raised.
    """
    if details is None:
        return ()
    if not isinstance(details, str):
        raise TypeError("details must be a string or None")
    found: list[tuple[str, int]] = []
    for match in _LOCATION.finditer(details):
        path = match["path"].replace("\\", "/")
        if path.startswith("./"):
            path = path[2:]
        if path.startswith(("/", "../")) or int(match["line"]) < 1:
            continue
        entry = (path, int(match["line"]))
        if entry not in found:
            found.append(entry)
    return tuple(found[-MAX_LOCATIONS:])


@dataclass(frozen=True)
class CaseEvidence:
    """One executed test: its outcome, failure evidence and executed lines."""
    classname: str
    name: str
    outcome: str
    test_id: str | None = None
    message: str | None = None
    locations: tuple[tuple[str, int], ...] = ()
    covered: tuple[tuple[str, tuple[int, ...]], ...] = ()

    @property
    def is_failing(self) -> bool:
        return self.outcome in FAILING_OUTCOMES

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dictionary."""
        return {
            "classname": self.classname,
            "name": self.name,
            "outcome": self.outcome,
            "test_id": self.test_id,
            "message": self.message,
            "locations": [{"path": path, "line": line} for path, line in self.locations],
            "covered": {path: list(lines) for path, lines in self.covered},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CaseEvidence:
        """Rebuild a CaseEvidence from a dictionary."""
        if not isinstance(data, dict):
            raise TypeError("test evidence must be a dictionary")
        classname, name, outcome = data["classname"], data["name"], data["outcome"]
        if not isinstance(classname, str) or not isinstance(name, str):
            raise ValueError("classname and name must be strings")
        if not isinstance(outcome, str) or outcome not in OUTCOMES:
            raise ValueError(f"outcome must be one of {OUTCOMES}")
        test_id, message = data.get("test_id"), data.get("message")
        for label, value in (("test_id", test_id), ("message", message)):
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{label} must be a string or None")
        locations, covered = data.get("locations", []), data.get("covered", {})
        if not isinstance(locations, list) or not isinstance(covered, dict):
            raise ValueError("locations must be a list and covered an object")
        return cls(
            classname=classname,
            name=name,
            outcome=outcome,
            test_id=test_id,
            message=message,
            locations=tuple(
                (_text(item["path"], "path"), _count(item["line"], "line", 1))
                for item in locations
            ),
            covered=tuple(
                (path, tuple(_count(line, "line", 1) for line in covered[path]))
                for path in sorted(covered)
            ),
        )


@dataclass(frozen=True)
class LineSpectrum:
    """How many failing and passing tests executed one line."""
    path: str
    line: int
    failed: int
    passed: int

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LineSpectrum:
        """Rebuild a LineSpectrum from a dictionary."""
        if not isinstance(data, dict):
            raise TypeError("spectrum entry must be a dictionary")
        return cls(
            path=_text(data["path"], "path"),
            line=_count(data["line"], "line", 1),
            failed=_count(data["failed"], "failed"),
            passed=_count(data["passed"], "passed"),
        )


@dataclass(frozen=True)
class CoverageEvidence:
    """Coverage and execution evidence for one checkout."""
    repository_head: str
    suite_status: str
    coverage_available: bool
    tests: tuple[CaseEvidence, ...]
    spectrum: tuple[LineSpectrum, ...]

    @property
    def failing_tests(self) -> tuple[CaseEvidence, ...]:
        return tuple(item for item in self.tests if item.is_failing)

    def counts(self) -> dict[str, int]:
        """Return the number of tests in total, failing, passing and with coverage."""
        return {
            "tests": len(self.tests),
            "failing": len(self.failing_tests),
            "passing": sum(1 for item in self.tests if item.outcome == "passed"),
            "with_coverage": sum(1 for item in self.tests if item.test_id is not None),
        }

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dictionary."""
        return {
            "repository_head": self.repository_head,
            "suite_status": self.suite_status,
            "coverage_available": self.coverage_available,
            "tests": [item.to_dict() for item in self.tests],
            "spectrum": [
                {"path": x.path, "line": x.line, "failed": x.failed, "passed": x.passed}
                for x in self.spectrum
            ],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CoverageEvidence:
        """Rebuild a CoverageEvidence from a dictionary."""
        if not isinstance(data, dict):
            raise TypeError("coverage evidence must be a dictionary")
        status, available = data["suite_status"], data["coverage_available"]
        if not isinstance(status, str) or status not in STATUSES:
            raise ValueError(f"suite_status must be one of {STATUSES}")
        if not isinstance(available, bool):
            raise ValueError("coverage_available must be a boolean")
        tests, spectrum = data["tests"], data["spectrum"]
        if not isinstance(tests, list) or not isinstance(spectrum, list):
            raise ValueError("tests and spectrum must be lists")
        return cls(
            repository_head=_text(data["repository_head"], "repository_head"),
            suite_status=status,
            coverage_available=available,
            tests=tuple(CaseEvidence.from_dict(item) for item in tests),
            spectrum=tuple(LineSpectrum.from_dict(item) for item in spectrum),
        )


def build_coverage_evidence(execution: SuiteExecution) -> CoverageEvidence:
    """Derive the S5 evidence from the S4 test execution."""
    if not isinstance(execution, SuiteExecution):
        raise TypeError("execution must be a SuiteExecution")

    records = {}
    for record in execution.coverage:
        records.setdefault(junit_identity(record.test_id), record)

    tests: list[CaseEvidence] = []
    for case in execution.tests:
        record = records.get((case.classname, case.name))
        failing = case.outcome in FAILING_OUTCOMES
        tests.append(CaseEvidence(
            classname=case.classname,
            name=case.name,
            outcome=case.outcome,
            test_id=record.test_id if record is not None else None,
            message=case.message,
            locations=parse_failure_locations(case.details) if failing else (),
            covered=record.files if record is not None else (),
        ))
    tests.sort(key=lambda item: (item.classname, item.name))

    failed_hits: dict[tuple[str, int], int] = {}
    passed_hits: dict[tuple[str, int], int] = {}
    for item in tests:
        if item.is_failing:
            target = failed_hits
        elif item.outcome == "passed":
            target = passed_hits
        else:
            continue
        for path, lines in item.covered:
            for line in lines:
                target[(path, line)] = target.get((path, line), 0) + 1

    spectrum = tuple(
        LineSpectrum(path, line, failed_hits[(path, line)], passed_hits.get((path, line), 0))
        for path, line in sorted(failed_hits)
    )

    return CoverageEvidence(
        repository_head=execution.repository_head,
        suite_status=execution.status,
        coverage_available=bool(execution.coverage),
        tests=tuple(tests),
        spectrum=spectrum,
    )
