"""Static analysers used by S3.

None of them imports or executes repository code. The built-in analyser
needs only the standard library and is always available. Ruff and Pyright
are optional: when the program is not installed the analyser reports the
tool as "unavailable" instead of failing, and a tool that crashes or times
out is reported as "failed". The evidence then says exactly which tools
contributed.
"""
from __future__ import annotations

import ast
import hashlib
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.repository.evidence import (
    Diagnostic,
    ToolRun,
    parse_pyright_json,
    parse_ruff_json,
)
from apr.repository.intake import RepositoryFile, RepositoryInspection

ToolRunner = Callable[[Sequence[str], Path], "subprocess.CompletedProcess[str]"]

TOOL_TIMEOUT_SECONDS = 120
BUILTIN_TOOL = "apr-builtin"

_IDENTIFIER = re.compile(r"[A-Za-z_]\w*")
_MUTABLE_NODES = (
    ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp,
)
_MUTABLE_CALLS = ("list", "dict", "set")
_TERMINATORS = (ast.Return, ast.Raise, ast.Continue, ast.Break)
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


@dataclass(frozen=True)
class AnalysisResult:
    """The diagnostics of one tool and what happened when it ran."""
    tool: ToolRun
    diagnostics: tuple[Diagnostic, ...] = ()


@runtime_checkable
class StaticAnalyzer(Protocol):
    """Anything S3 can ask for diagnostics about an inspected checkout."""

    def analyze(self, inspection: RepositoryInspection) -> AnalysisResult:
        ...


def _checkout_root(inspection: object) -> Path:
    if not isinstance(inspection, RepositoryInspection):
        raise TypeError("inspection must be a RepositoryInspection")
    root = Path(inspection.root).resolve()
    if not root.is_dir():
        raise PermanentStageError("Inspected repository root is no longer available")
    return root


def _read_verified(root: Path, item: RepositoryFile) -> bytes:
    """Read a listed file and make sure it is still the inspected content."""
    try:
        resolved = (root / item.path).resolve(strict=True)
    except OSError as exc:
        raise PermanentStageError(f"Inspected file is no longer available: {item.path}") from exc
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise PermanentStageError(f"Inspected path is not a repository file: {item.path}")
    try:
        content = resolved.read_bytes()
    except OSError as exc:
        raise TransientStageError(f"Inspected file could not be read: {item.path}") from exc
    if hashlib.sha256(content).hexdigest() != item.sha256:
        raise PermanentStageError(f"Inspected file changed since the inspection: {item.path}")
    return content


class _Checker(ast.NodeVisitor):
    """A small set of checks for patterns that often hide real defects."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.findings: list[Diagnostic] = []
        self._used: set[str] = set()

    def _add(self, rule: str, message: str, node: ast.AST) -> None:
        self.findings.append(Diagnostic(
            tool=BUILTIN_TOOL, rule=rule, message=message, path=self.path,
            line=getattr(node, "lineno", 0),
            column=getattr(node, "col_offset", -1) + 1,
            severity="warning", source=BUILTIN_TOOL,
        ))

    def check_module(self, tree: ast.Module) -> None:
        imported: list[tuple[str, ast.stmt]] = []
        for statement in tree.body:
            if isinstance(statement, ast.Import):
                for alias in statement.names:
                    imported.append((alias.asname or alias.name.split(".")[0], statement))
            elif isinstance(statement, ast.ImportFrom) and statement.module != "__future__":
                for alias in statement.names:
                    if alias.name != "*":
                        imported.append((alias.asname or alias.name, statement))
        self.visit(tree)
        # A package __init__ imports names in order to re-export them.
        if Path(self.path).name == "__init__.py":
            return
        for name, statement in imported:
            if name not in self._used:
                self._add("unused-import", f"'{name}' is imported but never used", statement)

    def generic_visit(self, node: ast.AST) -> None:
        for name in ("body", "orelse", "finalbody"):
            block = getattr(node, name, None)
            if isinstance(block, list) and block and isinstance(block[0], ast.stmt):
                self._check_block(block)
        super().generic_visit(node)

    def _check_block(self, block: list[ast.stmt]) -> None:
        defined: dict[str, int] = {}
        for position, statement in enumerate(block):
            if isinstance(statement, _DEFINITIONS) and not statement.decorator_list:
                if statement.name in defined:
                    self._add(
                        "redefinition",
                        f"'{statement.name}' replaces the definition on line "
                        f"{defined[statement.name]}",
                        statement,
                    )
                defined[statement.name] = statement.lineno
            if isinstance(statement, _TERMINATORS) and position + 1 < len(block):
                self._add(
                    "unreachable-code", "This statement can never run", block[position + 1]
                )
                break

    def visit_Name(self, node: ast.Name) -> None:
        self._used.add(node.id)

    def visit_Constant(self, node: ast.Constant) -> None:
        # Names inside __all__ and inside string annotations count as used.
        if isinstance(node.value, str) and len(node.value) <= 200:
            self._used.update(_IDENTIFIER.findall(node.value))

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._check_defaults(node)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._check_defaults(node)
        self.generic_visit(node)

    def _check_defaults(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is None:
                continue
            is_call = (
                isinstance(default, ast.Call)
                and isinstance(default.func, ast.Name)
                and default.func.id in _MUTABLE_CALLS
            )
            if isinstance(default, _MUTABLE_NODES) or is_call:
                self._add(
                    "mutable-default",
                    f"'{node.name}' has a mutable default argument shared by all calls",
                    default,
                )

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is None:
            self._add(
                "bare-except",
                "Bare 'except:' also catches SystemExit and KeyboardInterrupt",
                node,
            )
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        operands = [node.left, *node.comparators]
        for position, operator in enumerate(node.ops):
            if isinstance(operator, (ast.Eq, ast.NotEq)) and any(
                isinstance(item, ast.Constant) and item.value is None
                for item in operands[position:position + 2]
            ):
                self._add(
                    "none-comparison", "Comparison to None should use 'is' or 'is not'", node
                )
                break
        self.generic_visit(node)


class BuiltinAnalyzer:
    """Standard-library analyser: syntax errors and a few defect patterns."""

    def analyze(self, inspection: RepositoryInspection) -> AnalysisResult:
        root = _checkout_root(inspection)
        findings: list[Diagnostic] = []
        files = inspection.python_files
        for item in files:
            content = _read_verified(root, item)
            checker = _Checker(item.path)
            try:
                checker.check_module(ast.parse(content, filename=item.path))
            except SyntaxError as exc:
                findings.append(Diagnostic(
                    BUILTIN_TOOL, "syntax-error", exc.msg or "invalid syntax", item.path,
                    exc.lineno or 0, exc.offset or 0, "error", BUILTIN_TOOL,
                ))
                continue
            except (ValueError, RecursionError) as exc:
                findings.append(Diagnostic(
                    BUILTIN_TOOL, "syntax-error", str(exc) or type(exc).__name__,
                    item.path, 0, 0, "error", BUILTIN_TOOL,
                ))
                continue
            findings.extend(checker.findings)
        return AnalysisResult(
            ToolRun(BUILTIN_TOOL, "ok", f"{len(files)} Python files checked"),
            tuple(sorted(findings, key=lambda x: (x.path, x.line, x.column, x.rule))),
        )


def _default_tool_runner(
    arguments: Sequence[str], cwd: Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(arguments), cwd=cwd, check=False, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=TOOL_TIMEOUT_SECONDS,
    )


class _ExternalAnalyzer:
    """Runs an installed analysis program and normalises its JSON output."""

    name = ""
    arguments: tuple[str, ...] = ()

    def __init__(
        self, *, executable: str | None = None, runner: ToolRunner | None = None
    ) -> None:
        if executable is not None and (not isinstance(executable, str) or not executable):
            raise ValueError("executable must be a non-empty string or None")
        if runner is not None and not callable(runner):
            raise TypeError("runner must be callable or None")
        self._executable = executable or self.name
        self._runner = runner

    def _parse(self, output: str, root: Path) -> tuple[Diagnostic, ...]:
        raise NotImplementedError

    def _result(self, status: str, detail: str) -> AnalysisResult:
        return AnalysisResult(ToolRun(self.name, status, detail))

    def analyze(self, inspection: RepositoryInspection) -> AnalysisResult:
        root = _checkout_root(inspection)
        runner = self._runner
        if runner is None:
            if shutil.which(self._executable) is None:
                return self._result("unavailable", f"{self._executable} is not installed")
            runner = _default_tool_runner
        try:
            completed = runner([self._executable, *self.arguments], root)
        except subprocess.TimeoutExpired:
            return self._result("failed", "timed out")
        except OSError as exc:
            return self._result("failed", f"could not start: {exc}")
        # Exit code 1 means "diagnostics were found" for both tools.
        if completed.returncode not in (0, 1):
            lines = (completed.stderr or completed.stdout or "").strip().splitlines()
            return self._result(
                "failed",
                f"exit code {completed.returncode}: {lines[-1] if lines else 'no output'}",
            )
        try:
            parsed = self._parse(completed.stdout or "", root)
        except PermanentStageError as exc:
            return self._result("failed", exc.message)
        listed = {item.path for item in inspection.python_files}
        kept = tuple(item for item in parsed if item.path in listed)
        return AnalysisResult(ToolRun(self.name, "ok", f"{len(kept)} diagnostics"), kept)


class RuffAnalyzer(_ExternalAnalyzer):
    """Ruff with its default rules; the configuration of the repository is ignored."""

    name = "ruff"
    arguments = (
        "check", "--output-format", "json", "--no-cache", "--isolated",
        "--no-fix", "--exit-zero", ".",
    )

    def _parse(self, output: str, root: Path) -> tuple[Diagnostic, ...]:
        return parse_ruff_json(output, root=root)


class PyrightAnalyzer(_ExternalAnalyzer):
    """Pyright type checking. Not part of the defaults: it may need network access."""

    name = "pyright"
    arguments = ("--outputjson", ".")

    def _parse(self, output: str, root: Path) -> tuple[Diagnostic, ...]:
        return parse_pyright_json(output, root=root)


def default_analyzers() -> tuple[StaticAnalyzer, ...]:
    """The analysers S3 uses when none are given."""
    return (BuiltinAnalyzer(), RuffAnalyzer())
