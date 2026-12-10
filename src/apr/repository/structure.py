"""Deterministic, read-only AST analysis of a prepared Python repository."""
from __future__ import annotations

import ast
import tokenize
from dataclasses import dataclass
from pathlib import Path

from apr.contracts.errors import PermanentStageError
from apr.repository.intake import RepositoryInspection


@dataclass(frozen=True)
class SymbolDefinition:
    path: str
    qualified_name: str
    kind: str
    line_start: int
    line_end: int


@dataclass(frozen=True)
class ImportReference:
    path: str
    line: int
    module: str
    imported_name: str | None = None
    alias: str | None = None


@dataclass(frozen=True)
class CallReference:
    path: str
    line: int
    caller: str
    callee: str


@dataclass(frozen=True)
class ParseFailure:
    path: str
    line: int
    column: int
    message: str


@dataclass(frozen=True)
class RepositoryStructure:
    root: str
    head_commit: str
    modules: tuple[str, ...]
    symbols: tuple[SymbolDefinition, ...]
    imports: tuple[ImportReference, ...]
    calls: tuple[CallReference, ...]
    parse_failures: tuple[ParseFailure, ...]


def _call_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parts: list[str] = []
        current: ast.expr = node
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            parts.append(current.id)
        else:
            parts.append(type(current).__name__)
        return ".".join(reversed(parts))
    if isinstance(node, ast.Call):
        return _call_name(node.func)
    return type(node).__name__


class _ModuleVisitor(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.symbols: list[SymbolDefinition] = []
        self.imports: list[ImportReference] = []
        self.calls: list[CallReference] = []
        self._scope: list[str] = []

    @property
    def owner(self) -> str:
        return ".".join(self._scope) if self._scope else "<module>"

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node, "function")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node, "async_function")

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef, kind: str) -> None:
        qualified = ".".join([*self._scope, node.name])
        self.symbols.append(SymbolDefinition(
            self.path, qualified, kind, node.lineno, getattr(node, "end_lineno", node.lineno)
        ))
        self._scope.append(node.name)
        self.generic_visit(node)
        self._scope.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        qualified = ".".join([*self._scope, node.name])
        self.symbols.append(SymbolDefinition(
            self.path, qualified, "class", node.lineno, getattr(node, "end_lineno", node.lineno)
        ))
        self._scope.append(node.name)
        self.generic_visit(node)
        self._scope.pop()

    def visit_Import(self, node: ast.Import) -> None:
        for item in node.names:
            self.imports.append(ImportReference(
                self.path, node.lineno, item.name, None, item.asname
            ))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = "." * node.level + (node.module or "")
        for item in node.names:
            self.imports.append(ImportReference(
                self.path, node.lineno, module, item.name, item.asname
            ))

    def visit_Call(self, node: ast.Call) -> None:
        self.calls.append(CallReference(
            self.path, node.lineno, self.owner, _call_name(node.func)
        ))
        self.generic_visit(node)


def analyze_repository_structure(
    inspection: RepositoryInspection,
) -> RepositoryStructure:
    """Parse only Python files listed in an inspection; never import or execute them.

    Syntax and decoding failures are returned as data so one malformed module does
    not prevent analysis of the remaining repository.
    """
    if not isinstance(inspection, RepositoryInspection):
        raise TypeError("inspection must be a RepositoryInspection")
    root = Path(inspection.root).resolve()
    if not root.is_dir():
        raise PermanentStageError("Inspected repository root is no longer available")

    modules: list[str] = []
    symbols: list[SymbolDefinition] = []
    imports: list[ImportReference] = []
    calls: list[CallReference] = []
    failures: list[ParseFailure] = []

    for item in inspection.python_files:
        candidate = root / item.path
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise PermanentStageError(f"Inspected file is no longer available: {item.path}") from exc
        if not resolved.is_relative_to(root) or not resolved.is_file():
            raise PermanentStageError(f"Inspected path is not a repository file: {item.path}")
        try:
            with tokenize.open(resolved) as source_file:
                source = source_file.read()
            tree = ast.parse(source, filename=item.path)
        except SyntaxError as exc:
            failures.append(ParseFailure(
                item.path, exc.lineno or 0, exc.offset or 0, exc.msg
            ))
            continue
        except (UnicodeError, OSError) as exc:
            failures.append(ParseFailure(item.path, 0, 0, str(exc)))
            continue

        visitor = _ModuleVisitor(item.path)
        visitor.visit(tree)
        modules.append(item.path)
        symbols.extend(visitor.symbols)
        imports.extend(visitor.imports)
        calls.extend(visitor.calls)

    return RepositoryStructure(
        root=str(root),
        head_commit=inspection.head_commit,
        modules=tuple(sorted(modules)),
        symbols=tuple(sorted(symbols, key=lambda x: (x.path, x.line_start, x.qualified_name))),
        imports=tuple(sorted(imports, key=lambda x: (x.path, x.line, x.module, x.imported_name or ""))),
        calls=tuple(sorted(calls, key=lambda x: (x.path, x.line, x.caller, x.callee))),
        parse_failures=tuple(sorted(failures, key=lambda x: (x.path, x.line, x.column))),
    )
