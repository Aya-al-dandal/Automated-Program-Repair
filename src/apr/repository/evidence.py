"""Normalize static-analysis and traceback output into provenance-aware evidence."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from apr.contracts.errors import PermanentStageError
from apr.repository.intake import RepositoryInspection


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


@dataclass(frozen=True)
class TracebackFrame:
    path: str
    line: int
    function: str
    source_line: str | None = None


@dataclass(frozen=True)
class InitialEvidence:
    repository_head: str
    diagnostics: tuple[Diagnostic, ...]
    traceback_frames: tuple[TracebackFrame, ...]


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


def parse_ruff_json(payload: str, *, root: str | Path) -> tuple[Diagnostic, ...]:
    """Parse Ruff's JSON output without executing Ruff or repository code."""
    try:
        records = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise PermanentStageError(f"Invalid Ruff JSON output: {exc}") from exc
    if not isinstance(records, list):
        raise PermanentStageError("Ruff JSON output must be a list")
    base = Path(root).resolve()
    findings: list[Diagnostic] = []
    for record in records:
        if not isinstance(record, dict):
            raise PermanentStageError("Ruff diagnostic entries must be objects")
        location = record.get("location") or {}
        end = record.get("end_location") or {}
        filename = record.get("filename")
        if not isinstance(filename, str):
            raise PermanentStageError("Ruff diagnostic is missing filename")
        findings.append(Diagnostic(
            tool="ruff",
            rule=str(record.get("code") or "unknown"),
            message=str(record.get("message") or ""),
            path=_relative_path(base, filename),
            line=int(location.get("row") or 0),
            column=int(location.get("column") or 0),
            severity="error",
            source="ruff",
        ))
    return tuple(sorted(findings, key=lambda x: (x.path, x.line, x.column, x.rule)))


def parse_pyright_json(payload: str, *, root: str | Path) -> tuple[Diagnostic, ...]:
    """Parse Pyright --outputjson diagnostics."""
    try:
        document = json.loads(payload)
    except json.JSONDecodeError as exc:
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
        start = record.get("range", {}).get("start", {})
        severity = str(record.get("severity") or "information").lower()
        findings.append(Diagnostic(
            tool="pyright",
            rule=str(record.get("rule") or "unknown"),
            message=str(record.get("message") or ""),
            path=_relative_path(base, filename),
            line=int(start.get("line", -1)) + 1,
            column=int(start.get("character", -1)) + 1,
            severity=severity,
            source="pyright",
        ))
    return tuple(sorted(findings, key=lambda x: (x.path, x.line, x.column, x.rule)))


def parse_traceback_frames(text: str, *, root: str | Path) -> tuple[TracebackFrame, ...]:
    """Extract Python traceback frames that point inside the inspected checkout."""
    base = Path(root).resolve()
    frames: list[TracebackFrame] = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        if line.startswith('File "') and '", line ' in line:
            try:
                filename, remainder = line[6:].split('", line ', 1)
                number_text, function_part = remainder.split(", in ", 1)
                number = int(number_text)
                function = function_part.strip()
                relative = _relative_path(base, filename)
            except (ValueError, PermanentStageError):
                index += 1
                continue
            source_line = lines[index + 1].strip() if index + 1 < len(lines) else None
            frames.append(TracebackFrame(relative, number, function, source_line))
        index += 1
    return tuple(frames)


def build_initial_evidence(
    inspection: RepositoryInspection,
    *,
    ruff_output: str | None = None,
    pyright_output: str | None = None,
    traceback: str | None = None,
) -> InitialEvidence:
    """Combine already-collected tool outputs; no subprocesses are launched here."""
    if not isinstance(inspection, RepositoryInspection):
        raise TypeError("inspection must be a RepositoryInspection")
    diagnostics: list[Diagnostic] = []
    if ruff_output is not None:
        diagnostics.extend(parse_ruff_json(ruff_output, root=inspection.root))
    if pyright_output is not None:
        diagnostics.extend(parse_pyright_json(pyright_output, root=inspection.root))
    frames = parse_traceback_frames(traceback or "", root=inspection.root)
    return InitialEvidence(
        repository_head=inspection.head_commit,
        diagnostics=tuple(sorted(
            diagnostics, key=lambda x: (x.path, x.line, x.column, x.tool, x.rule)
        )),
        traceback_frames=frames,
    )
