"""Normalize static-analysis and traceback output into provenance-aware evidence."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Iterable

from apr.contracts.errors import PermanentStageError
from apr.repository.intake import RepositoryInspection
from apr.repository.structure import (
    RepositoryStructure,
    SymbolDefinition,
    _record_from_dict,
)

SEVERITIES = ("error", "warning", "information")
TOOL_STATUSES = ("ok", "unavailable", "failed")

_EXCEPTION_LINE = re.compile(r"^[A-Za-z_][\w.]*(: .*)?$")
_MARKER_LINE = re.compile(r"^[~^ ]+$")


@dataclass(frozen=True)
class Diagnostic:
    tool: str
    rule: str
    message: str
    path: str
    line: int
    column: int
    severity: str
    source: str
    symbol: str | None = None


@dataclass(frozen=True)
class TracebackFrame:
    path: str
    line: int
    function: str
    source_line: str | None = None
    symbol: str | None = None


@dataclass(frozen=True)
class ToolRun:
    """What happened when one analysis tool was asked to run."""
    name: str
    status: str
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("name must be a non-empty string")
        if self.status not in TOOL_STATUSES:
            raise ValueError(f"status must be one of {TOOL_STATUSES}")
        if not isinstance(self.detail, str):
            raise ValueError("detail must be a string")


@dataclass(frozen=True)
class InitialEvidence:
    repository_head: str
    diagnostics: tuple[Diagnostic, ...]
    traceback_frames: tuple[TracebackFrame, ...]
    exception: str | None = None
    tools: tuple[ToolRun, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dictionary."""
        return {
            "repository_head": self.repository_head,
            "diagnostics": [asdict(item) for item in self.diagnostics],
            "traceback_frames": [asdict(item) for item in self.traceback_frames],
            "exception": self.exception,
            "tools": [asdict(item) for item in self.tools],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InitialEvidence:
        """Rebuild an InitialEvidence from a dictionary."""
        if not isinstance(data, dict):
            raise TypeError("evidence data must be a dictionary")
        head, exception = data["repository_head"], data.get("exception")
        if not isinstance(head, str) or not head:
            raise ValueError("repository_head must be a non-empty string")
        if exception is not None and not isinstance(exception, str):
            raise ValueError("exception must be a string or None")

        def records(name: str, record_type: type) -> tuple:
            items = data[name]
            if not isinstance(items, list):
                raise ValueError(f"{name} must be a list")
            return tuple(_record_from_dict(record_type, item) for item in items)

        return cls(
            repository_head=head,
            diagnostics=records("diagnostics", Diagnostic),
            traceback_frames=records("traceback_frames", TracebackFrame),
            exception=exception,
            tools=records("tools", ToolRun),
        )


def _relative_path(root: Path, raw: str) -> str:
    candidate = Path(raw)
    if candidate.is_absolute():
        try:
            candidate = candidate.resolve().relative_to(root)
        except (OSError, ValueError) as exc:
            raise PermanentStageError(f"Evidence path is outside repository: {raw}") from exc
    normalized = candidate.as_posix()
    if not normalized or normalized == "." or ".." in candidate.parts:
        raise PermanentStageError(f"Invalid evidence path: {raw}")
    return normalized


def _mapping(value: object, what: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise PermanentStageError(f"{what} must be an object")
    return value


def _number(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PermanentStageError(f"{what} must be an integer")
    return max(value, 0)


def _text(value: object, default: str) -> str:
    return value if isinstance(value, str) and value else default


def parse_ruff_json(payload: str, *, root: str | Path) -> tuple[Diagnostic, ...]:
    """Parse Ruff's JSON output without executing Ruff or repository code.

    Ruff reports a syntax error with a null code; it is given the rule
    "syntax-error" and severity "error". Lint rules have severity "warning".
    """
    try:
        records = json.loads(payload)
    except (json.JSONDecodeError, TypeError) as exc:
        raise PermanentStageError(f"Invalid Ruff JSON output: {exc}") from exc
    if not isinstance(records, list):
        raise PermanentStageError("Ruff JSON output must be a list")
    base = Path(root).resolve()
    findings: list[Diagnostic] = []
    for record in records:
        if not isinstance(record, dict):
            raise PermanentStageError("Ruff diagnostic entries must be objects")
        location = _mapping(record.get("location"), "Ruff location")
        filename = record.get("filename")
        if not isinstance(filename, str):
            raise PermanentStageError("Ruff diagnostic is missing filename")
        code = record.get("code")
        is_syntax = not code or code == "invalid-syntax" or str(code).startswith("E9")
        findings.append(Diagnostic(
            tool="ruff",
            rule=_text(code, "syntax-error"),
            message=_text(record.get("message"), ""),
            path=_relative_path(base, filename),
            line=_number(location.get("row", 0), "Ruff row"),
            column=_number(location.get("column", 0), "Ruff column"),
            severity="error" if is_syntax else "warning",
            source="ruff",
        ))
    return tuple(sorted(findings, key=lambda x: (x.path, x.line, x.column, x.rule)))


def parse_pyright_json(payload: str, *, root: str | Path) -> tuple[Diagnostic, ...]:
    """Parse Pyright --outputjson diagnostics (positions become one-based)."""
    try:
        document = json.loads(payload)
    except (json.JSONDecodeError, TypeError) as exc:
        raise PermanentStageError(f"Invalid Pyright JSON output: {exc}") from exc
    if not isinstance(document, dict) or not isinstance(document.get("generalDiagnostics"), list):
        raise PermanentStageError("Pyright output must contain generalDiagnostics")
    base = Path(root).resolve()
    findings: list[Diagnostic] = []
    for record in document["generalDiagnostics"]:
        if not isinstance(record, dict):
            raise PermanentStageError("Pyright diagnostic entries must be objects")
        filename = record.get("file")
        if not isinstance(filename, str):
            raise PermanentStageError("Pyright diagnostic is missing file")
        start = _mapping(
            _mapping(record.get("range"), "Pyright range").get("start"),
            "Pyright range start",
        )
        severity = _text(record.get("severity"), "information").lower()
        findings.append(Diagnostic(
            tool="pyright",
            rule=_text(record.get("rule"), "unknown"),
            message=_text(record.get("message"), ""),
            path=_relative_path(base, filename),
            line=_number(start["line"], "Pyright line") + 1 if "line" in start else 0,
            column=_number(start["character"], "Pyright character") + 1
            if "character" in start else 0,
            severity=severity if severity in SEVERITIES else "information",
            source="pyright",
        ))
    return tuple(sorted(findings, key=lambda x: (x.path, x.line, x.column, x.rule)))


def parse_traceback_frames(text: str, *, root: str | Path) -> tuple[TracebackFrame, ...]:
    """Extract Python traceback frames that point inside the inspected checkout.

    Frames of pseudo files such as "<stdin>" or "<frozen importlib._bootstrap>"
    and frames outside the checkout are left out.
    """
    base = Path(root).resolve()
    frames: list[TracebackFrame] = []
    lines = text.splitlines()
    for index, raw in enumerate(lines):
        line = raw.strip()
        if not (line.startswith('File "') and '", line ' in line):
            continue
        try:
            filename, remainder = line[6:].split('", line ', 1)
            number_text, _, function_part = remainder.partition(", in ")
            number = int(number_text)
            if filename.startswith("<"):
                continue
            relative = _relative_path(base, filename)
        except (ValueError, PermanentStageError):
            continue
        source_line = None
        if index + 1 < len(lines):
            following = lines[index + 1]
            stripped = following.strip()
            if (
                following[:1].isspace()
                and stripped
                and not stripped.startswith('File "')
                and not _MARKER_LINE.match(stripped)
            ):
                source_line = stripped
        frames.append(TracebackFrame(
            relative, number, function_part.strip() or "<unknown>", source_line
        ))
    return tuple(frames)


def parse_traceback_exception(text: str) -> str | None:
    """Return the final "ExceptionType: message" line of a traceback, if any."""
    if "Traceback (most recent call last)" not in text:
        return None
    for raw in reversed(text.splitlines()):
        if not raw.strip():
            continue
        if raw[:1].isspace() or raw.startswith("Traceback "):
            return None
        return raw.strip() if _EXCEPTION_LINE.match(raw.strip()) else None
    return None


def _symbol_index(structure: RepositoryStructure) -> dict[str, list[SymbolDefinition]]:
    index: dict[str, list[SymbolDefinition]] = {}
    for symbol in structure.symbols:
        index.setdefault(symbol.path, []).append(symbol)
    return index


def _enclosing_symbol(
    index: dict[str, list[SymbolDefinition]], path: str, line: int
) -> str | None:
    """Return the innermost symbol of the file that contains the line."""
    containing = [
        item for item in index.get(path, ())
        if item.line_start <= line <= item.line_end
    ]
    if not containing:
        return None
    best = min(containing, key=lambda x: (x.line_end - x.line_start, -x.line_start))
    return best.qualified_name


def build_initial_evidence(
    inspection: RepositoryInspection,
    *,
    ruff_output: str | None = None,
    pyright_output: str | None = None,
    traceback: str | None = None,
    structure: RepositoryStructure | None = None,
    diagnostics: Iterable[Diagnostic] = (),
    tools: Iterable[ToolRun] = (),
) -> InitialEvidence:
    """Combine already-collected tool outputs; no subprocesses are launched here.

    Duplicate diagnostics are removed. When a structure (the S2 result) is
    given, every diagnostic and traceback frame is labelled with the
    innermost symbol that contains its line.
    """
    if not isinstance(inspection, RepositoryInspection):
        raise TypeError("inspection must be a RepositoryInspection")
    if structure is not None and not isinstance(structure, RepositoryStructure):
        raise TypeError("structure must be a RepositoryStructure or None")
    collected = list(diagnostics)
    if not all(isinstance(item, Diagnostic) for item in collected):
        raise TypeError("diagnostics must contain only Diagnostic objects")
    tool_runs = tuple(tools)
    if not all(isinstance(item, ToolRun) for item in tool_runs):
        raise TypeError("tools must contain only ToolRun objects")
    if ruff_output is not None:
        collected.extend(parse_ruff_json(ruff_output, root=inspection.root))
    if pyright_output is not None:
        collected.extend(parse_pyright_json(pyright_output, root=inspection.root))
    frames = list(parse_traceback_frames(traceback or "", root=inspection.root))
    if structure is not None:
        index = _symbol_index(structure)
        collected = [
            replace(item, symbol=_enclosing_symbol(index, item.path, item.line))
            for item in collected
        ]
        frames = [
            replace(item, symbol=_enclosing_symbol(index, item.path, item.line))
            for item in frames
        ]
    return InitialEvidence(
        repository_head=inspection.head_commit,
        diagnostics=tuple(sorted(
            set(collected),
            key=lambda x: (x.path, x.line, x.column, x.tool, x.rule, x.message),
        )),
        traceback_frames=tuple(frames),
        exception=parse_traceback_exception(traceback or ""),
        tools=tool_runs,
    )
