"""Deterministic, read-only AST analysis of a prepared Python repository."""
from __future__ import annotations

import ast
import hashlib
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, TypeVar

from apr.contracts.errors import PermanentStageError, TransientStageError
from apr.repository.intake import RepositoryInspection

_Record = TypeVar("_Record")


def _record_from_dict(cls: type[_Record], data: object) -> _Record:
    """Rebuild one flat record (str, int and optional str fields only)."""
    if not isinstance(data, dict):
        raise TypeError(f"{cls.__name__} data must be a dictionary")
    values: dict[str, Any] = {}
    for item in fields(cls):
        optional = item.type == "str | None"
        if item.name not in data:
            if not optional:
                raise KeyError(item.name)
            values[item.name] = None
            continue
        value = data[item.name]
        if optional and value is None:
            pass
        elif item.type == "int":
            if not isinstance(value, int) or isinstance(value, bool):
                raise ValueError(f"{item.name} must be an integer")
        elif not isinstance(value, str):
            raise ValueError(f"{item.name} must be a string")
        values[item.name] = value
    return cls(**values)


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

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dictionary."""
        return {
            "root": self.root,
            "head_commit": self.head_commit,
            "modules": list(self.modules),
            "symbols": [asdict(item) for item in self.symbols],
            "imports": [asdict(item) for item in self.imports],
            "calls": [asdict(item) for item in self.calls],
            "parse_failures": [asdict(item) for item in self.parse_failures],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RepositoryStructure:
        """Rebuild a RepositoryStructure from a dictionary."""
        if not isinstance(data, dict):
            raise TypeError("structure data must be a dictionary")
        root, head, modules = data["root"], data["head_commit"], data["modules"]
        if not isinstance(root, str) or not root:
            raise ValueError("root must be a non-empty string")
        if not isinstance(head, str) or not head:
            raise ValueError("head_commit must be a non-empty string")
        if not isinstance(modules, list) or not all(
            isinstance(item, str) for item in modules
        ):
            raise ValueError("modules must be a list of strings")

        def records(name: str, record_type: type[_Record]) -> tuple[_Record, ...]:
            items = data[name]
            if not isinstance(items, list):
                raise ValueError(f"{name} must be a list")
            return tuple(_record_from_dict(record_type, item) for item in items)

        return cls(
            root=root,
            head_commit=head,
            modules=tuple(modules),
            symbols=records("symbols", SymbolDefinition),
            imports=records("imports", ImportReference),
            calls=records("calls", CallReference),
            parse_failures=records("parse_failures", ParseFailure),
        )


def _expression_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_expression_name(node.value)}.{node.attr}"
    if isinstance(node, ast.Call):
        return _expression_name(node.func)
    if isinstance(node, ast.Subscript):
        return _expression_name(node.value)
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
        self._visit_definition(node, "function")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_definition(node, "async_function")

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_definition(node, "class")

    def _visit_definition(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
        kind: str,
    ) -> None:
        qualified = ".".join([*self._scope, node.name])
        self.symbols.append(SymbolDefinition(
            self.path, qualified, kind, node.lineno, getattr(node, "end_lineno", node.lineno)
        ))
        # Decorators run in the enclosing scope, so their calls belong to it.
        for decorator in node.decorator_list:
            self.visit(decorator)
        self._scope.append(node.name)
        for name, value in ast.iter_fields(node):
            if name == "decorator_list":
                continue
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, ast.AST):
                    self.visit(child)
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
            self.path, node.lineno, self.owner, _expression_name(node.func)
        ))
        self.generic_visit(node)


def analyze_repository_structure(
    inspection: RepositoryInspection,
) -> RepositoryStructure:
    """Parse only Python files listed in an inspection; never import or execute them.

    Syntax and decoding failures are returned as data so one malformed module does
    not prevent analysis of the remaining repository. A file whose content no
    longer matches the hash recorded by the inspection is a permanent error,
    because the result would describe a different checkout.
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
            content = resolved.read_bytes()
        except OSError as exc:
            raise TransientStageError(f"Inspected file could not be read: {item.path}") from exc
        if hashlib.sha256(content).hexdigest() != item.sha256:
            raise PermanentStageError(f"Inspected file changed since the inspection: {item.path}")

        visitor = _ModuleVisitor(item.path)
        try:
            # ast.parse on bytes honours the encoding declaration of the file.
            visitor.visit(ast.parse(content, filename=item.path))
        except SyntaxError as exc:
            failures.append(ParseFailure(
                item.path, exc.lineno or 0, exc.offset or 0, exc.msg or "invalid syntax"
            ))
            continue
        except (ValueError, RecursionError) as exc:
            # Null bytes (older Python versions) or code nested too deeply.
            failures.append(ParseFailure(item.path, 0, 0, str(exc) or type(exc).__name__))
            continue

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
