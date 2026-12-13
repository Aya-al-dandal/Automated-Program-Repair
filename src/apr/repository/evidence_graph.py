"""Typed evidence graph built by stage S8.

The graph joins what the earlier stages found out about one checkout: the
code structure (S2), static findings and the failure report (S3), and the
per-test coverage with failing-test evidence (S5).  Every node and edge has
a kind from a closed set, so consumers can walk the graph without guessing.
A prior per code location summarises how much evidence points at it.  It is
a starting point for bug localisation, not a ranking.

Only the standard library is used: the project has no runtime dependencies
and the graph is small enough for plain dictionaries.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

from apr.repository.coverage_evidence import CoverageEvidence
from apr.repository.evidence import InitialEvidence
from apr.repository.structure import CallReference, RepositoryStructure

NODE_KINDS = ("file", "symbol", "test", "diagnostic", "exception", "hint")
EDGE_KINDS = (
    "contains",
    "imports",
    "calls",
    "covers",
    "fails_at",
    "reports",
    "raised_in",
    "points_to",
)
SOURCE_STATUSES = ("used", "empty", "not_integrated", "missing")
ROLE_SOURCE = "source"
ROLE_TEST = "test"

# Share of each kind of evidence in the prior of a code location.  The
# shares add up to 1, so a prior is always between 0 and 1.
PRIOR_WEIGHTS = (
    ("coverage", 0.40),
    ("failure", 0.25),
    ("traceback", 0.15),
    ("static", 0.10),
    ("hint", 0.10),
)
SEVERITY_WEIGHTS = {"error": 1.0, "warning": 0.5, "information": 0.25}
_SIGNAL_OF_EDGE = {
    "fails_at": "failure",
    "raised_in": "traceback",
    "reports": "static",
    "points_to": "hint",
}
_SIGNAL_NAMES = tuple(name for name, _ in PRIOR_WEIGHTS)


def _text(value: object, name: str, *, allow_empty: bool = True) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        raise ValueError(f"{name} must be a{'' if allow_empty else ' non-empty'} string")
    return value


def _optional_line(value: object, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer or null")
    return value


def _number(value: object, name: str, *, maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number) or number < 0 or (maximum is not None and number > maximum):
        raise ValueError(f"{name} is out of range")
    return number


def _mapping(data: object, name: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise TypeError(f"{name} must be an object")
    return data


def _items(data: dict[str, Any], name: str, *, required: bool) -> list[Any]:
    value = data[name] if required else data.get(name, [])
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list")
    return value


def _relative_path(value: object, name: str) -> str:
    path = _text(value, name, allow_empty=False)
    if path.startswith("/") or "\\" in path or ".." in path.split("/"):
        raise ValueError(f"{name} must be a relative path inside the checkout")
    return path


def path_role(path: str) -> str:
    """Return whether a file holds tests or code under test."""
    parts = path.split("/")
    name = parts[-1]
    if (
        name == "conftest.py"
        or name.startswith("test_")
        or name.endswith("_test.py")
        or any(part in ("tests", "test") for part in parts[:-1])
    ):
        return ROLE_TEST
    return ROLE_SOURCE


@dataclass(frozen=True, slots=True)
class Node:
    """One vertex.  status is the role of a file or symbol, the outcome of a
    test, or the severity of a diagnostic."""

    id: str
    kind: str
    label: str
    path: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    status: str = ""
    detail: str = ""

    @classmethod
    def from_dict(cls, data: object) -> Node:
        item = _mapping(data, "node")
        kind = _text(item["kind"], "node kind")
        if kind not in NODE_KINDS:
            raise ValueError(f"Unknown node kind: {kind!r}")
        path = item.get("path")
        return cls(
            id=_text(item["id"], "node id", allow_empty=False),
            kind=kind,
            label=_text(item["label"], "node label"),
            path=None if path is None else _relative_path(path, "node path"),
            line_start=_optional_line(item.get("line_start"), "line_start"),
            line_end=_optional_line(item.get("line_end"), "line_end"),
            status=_text(item.get("status", ""), "node status"),
            detail=_text(item.get("detail", ""), "node detail"),
        )


@dataclass(frozen=True, slots=True)
class Edge:
    """One directed, typed connection.  lines are the source lines that
    justify it, when there are any."""

    source: str
    target: str
    kind: str
    weight: float = 1.0
    lines: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "lines": list(self.lines)}

    @classmethod
    def from_dict(cls, data: object) -> Edge:
        item = _mapping(data, "edge")
        kind = _text(item["kind"], "edge kind")
        if kind not in EDGE_KINDS:
            raise ValueError(f"Unknown edge kind: {kind!r}")
        lines = _items(item, "lines", required=False)
        if any(_optional_line(line, "edge line") is None for line in lines):
            raise ValueError("edge lines must be integers")
        return cls(
            source=_text(item["source"], "edge source", allow_empty=False),
            target=_text(item["target"], "edge target", allow_empty=False),
            kind=kind,
            weight=_number(item.get("weight", 1.0), "edge weight"),
            lines=tuple(lines),
        )


@dataclass(frozen=True, slots=True)
class Prior:
    """Evidence summary for one code location, between 0 and 1."""

    node: str
    score: float
    signals: tuple[tuple[str, float], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"node": self.node, "score": self.score, "signals": dict(self.signals)}

    @classmethod
    def from_dict(cls, data: object) -> Prior:
        item = _mapping(data, "prior")
        signals = _mapping(item.get("signals", {}), "prior signals")
        if not set(signals) <= set(_SIGNAL_NAMES):
            raise ValueError("Unknown prior signal")
        return cls(
            node=_text(item["node"], "prior node", allow_empty=False),
            score=_number(item["score"], "prior score", maximum=1.0),
            signals=tuple(
                (name, _number(signals[name], "prior signal", maximum=1.0))
                for name in _SIGNAL_NAMES
                if name in signals
            ),
        )


@dataclass(frozen=True, slots=True)
class SourceStatus:
    """What happened to one input of the stage."""

    key: str
    status: str
    detail: str = ""

    @classmethod
    def from_dict(cls, data: object) -> SourceStatus:
        item = _mapping(data, "source")
        status = _text(item["status"], "source status")
        if status not in SOURCE_STATUSES:
            raise ValueError(f"Unknown source status: {status!r}")
        return cls(
            key=_text(item["key"], "source key", allow_empty=False),
            status=status,
            detail=_text(item.get("detail", ""), "source detail"),
        )


@dataclass(frozen=True, slots=True)
class Hint:
    """A code location named by evidence that S8 does not model itself,
    such as a defect description or the change history."""

    path: str
    line: int | None = None
    symbol: str | None = None
    detail: str = ""
    weight: float = 1.0

    def __post_init__(self) -> None:
        _relative_path(self.path, "hint path")
        _optional_line(self.line, "hint line")
        if self.symbol is not None:
            _text(self.symbol, "hint symbol", allow_empty=False)
        _text(self.detail, "hint detail")
        _number(self.weight, "hint weight", maximum=1.0)


@dataclass(frozen=True, slots=True)
class EvidenceGraph:
    """The evidence about one checkout as a typed, directed graph."""

    repository_head: str
    nodes: tuple[Node, ...]
    edges: tuple[Edge, ...]
    priors: tuple[Prior, ...] = ()
    sources: tuple[SourceStatus, ...] = ()
    unresolved_calls: int = 0
    external_imports: int = 0

    def node(self, node_id: str) -> Node | None:
        return next((item for item in self.nodes if item.id == node_id), None)

    def edges_from(self, node_id: str, kind: str | None = None) -> tuple[Edge, ...]:
        return tuple(
            edge
            for edge in self.edges
            if edge.source == node_id and (kind is None or edge.kind == kind)
        )

    def edges_to(self, node_id: str, kind: str | None = None) -> tuple[Edge, ...]:
        return tuple(
            edge
            for edge in self.edges
            if edge.target == node_id and (kind is None or edge.kind == kind)
        )

    def counts(self) -> dict[str, dict[str, int]]:
        nodes = {kind: 0 for kind in NODE_KINDS}
        edges = {kind: 0 for kind in EDGE_KINDS}
        for node in self.nodes:
            nodes[node.kind] += 1
        for edge in self.edges:
            edges[edge.kind] += 1
        return {"nodes": nodes, "edges": edges}

    def to_dict(self) -> dict[str, Any]:
        return {
            "repository_head": self.repository_head,
            "nodes": [asdict(node) for node in self.nodes],
            "edges": [edge.to_dict() for edge in self.edges],
            "priors": [prior.to_dict() for prior in self.priors],
            "sources": [asdict(source) for source in self.sources],
            "unresolved_calls": self.unresolved_calls,
            "external_imports": self.external_imports,
        }

    @classmethod
    def from_dict(cls, data: object) -> EvidenceGraph:
        item = _mapping(data, "graph")
        nodes = tuple(Node.from_dict(node) for node in _items(item, "nodes", required=True))
        known = {node.id for node in nodes}
        if len(known) != len(nodes):
            raise ValueError("node ids must be unique")
        edges = tuple(Edge.from_dict(edge) for edge in _items(item, "edges", required=True))
        for edge in edges:
            if edge.source not in known or edge.target not in known:
                raise ValueError(f"edge {edge.source!r} -> {edge.target!r} has an unknown end")
        priors = tuple(
            Prior.from_dict(prior) for prior in _items(item, "priors", required=False)
        )
        if any(prior.node not in known for prior in priors):
            raise ValueError("a prior names an unknown node")
        counters = []
        for name in ("unresolved_calls", "external_imports"):
            value = _optional_line(item.get(name, 0), name)
            if value is None:
                raise ValueError(f"{name} must be an integer")
            counters.append(value)
        return cls(
            repository_head=_text(item["repository_head"], "repository_head", allow_empty=False),
            nodes=nodes,
            edges=edges,
            priors=priors,
            sources=tuple(
                SourceStatus.from_dict(source)
                for source in _items(item, "sources", required=False)
            ),
            unresolved_calls=counters[0],
            external_imports=counters[1],
        )


class _Builder:
    def __init__(self) -> None:
        self.nodes: dict[str, Node] = {}
        self.edges: dict[tuple[str, str, str], Edge] = {}
        # path -> (first line, last line, node id) of every symbol in the file
        self.spans: dict[str, list[tuple[int, int, str]]] = {}
        self.by_name: dict[tuple[str, str], str] = {}
        # path -> local name -> (file that defines it, symbol in that file or "")
        self.bindings: dict[str, dict[str, tuple[str, str]]] = {}
        self.coverage_signal: dict[str, float] = {}
        self.unresolved_calls = 0
        self.external_imports = 0

    def file(self, path: str) -> str:
        node_id = f"file:{path}"
        if node_id not in self.nodes:
            self.nodes[node_id] = Node(node_id, "file", path, path=path, status=path_role(path))
        return node_id

    def link(
        self,
        source: str,
        target: str,
        kind: str,
        weight: float = 1.0,
        lines: Iterable[int] = (),
    ) -> None:
        key = (source, target, kind)
        merged = set(lines)
        previous = self.edges.get(key)
        if previous is not None:
            weight = max(weight, previous.weight)
            merged |= set(previous.lines)
        self.edges[key] = Edge(source, target, kind, round(weight, 6), tuple(sorted(merged)))

    def locate(self, path: str, line: int | None = None) -> str:
        """Return the innermost symbol that holds the line, or the file."""
        best: tuple[int, str] | None = None
        if line is not None:
            for start, end, node_id in self.spans.get(path, ()):
                if start <= line <= end and (best is None or end - start < best[0]):
                    best = (end - start, node_id)
        return best[1] if best is not None else self.file(path)

    def add_structure(self, structure: RepositoryStructure) -> None:
        for path in structure.modules:
            self.file(path)
        ordered = sorted(
            structure.symbols, key=lambda item: (item.path, item.line_start, item.qualified_name)
        )
        for symbol in ordered:
            self.file(symbol.path)
            node_id = f"symbol:{symbol.path}::{symbol.qualified_name}"
            if node_id in self.nodes:
                # The same name is defined again further down the file.
                node_id = f"{node_id}@{symbol.line_start}"
                if node_id in self.nodes:
                    continue
            self.nodes[node_id] = Node(
                node_id,
                "symbol",
                symbol.qualified_name,
                path=symbol.path,
                line_start=symbol.line_start,
                line_end=symbol.line_end,
                status=path_role(symbol.path),
                detail=symbol.kind,
            )
            self.spans.setdefault(symbol.path, []).append(
                (symbol.line_start, symbol.line_end, node_id)
            )
            self.by_name.setdefault((symbol.path, symbol.qualified_name), node_id)
        for node in [item for item in self.nodes.values() if item.kind == "symbol"]:
            parent = self.by_name.get((node.path or "", node.label.rpartition(".")[0]))
            if parent is None or parent == node.id:
                parent = self.file(node.path or "")
            self.link(parent, node.id, "contains")
        for index, failure in enumerate(structure.parse_failures):
            node_id = f"diagnostic:parse:{index}"
            self.nodes[node_id] = Node(
                node_id,
                "diagnostic",
                "parser:syntax-error",
                path=failure.path,
                line_start=failure.line,
                line_end=failure.line,
                status="error",
                detail=failure.message,
            )
            self.link(node_id, self.file(failure.path), "reports", 1.0, (failure.line,))
        self._add_imports(structure)
        for call in structure.calls:
            source = self.by_name.get((call.path, call.caller)) or self.file(call.path)
            target = self._resolve_call(call)
            if target is None:
                self.unresolved_calls += 1
            else:
                self.link(source, target, "calls", 1.0, (call.line,))

    def _module_file(self, dotted: str) -> str | None:
        if not dotted or dotted.startswith("."):
            return None
        base = dotted.replace(".", "/")
        for candidate in (
            f"{base}.py",
            f"{base}/__init__.py",
            f"src/{base}.py",
            f"src/{base}/__init__.py",
        ):
            if f"file:{candidate}" in self.nodes:
                return candidate
        return None

    def _add_imports(self, structure: RepositoryStructure) -> None:
        for item in structure.imports:
            local = self.bindings.setdefault(item.path, {})
            submodule = (
                self._module_file(f"{item.module}.{item.imported_name}")
                if item.imported_name
                else None
            )
            target = submodule or self._module_file(item.module)
            if target is None:
                self.external_imports += 1
                continue
            if item.imported_name is None:
                local[item.alias or item.module] = (target, "")
            elif submodule is not None:
                local[item.alias or item.imported_name] = (target, "")
            else:
                local[item.alias or item.imported_name] = (target, item.imported_name)
            if target != item.path:
                self.link(self.file(item.path), self.file(target), "imports", 1.0, (item.line,))

    def _resolve_call(self, call: CallReference) -> str | None:
        callee = call.callee
        if not callee:
            return None
        found = self.by_name.get((call.path, callee))
        if found is not None:
            return found
        head, _, rest = callee.partition(".")
        owner = call.caller.rpartition(".")[0]
        if head in ("self", "cls") and rest and owner:
            found = self.by_name.get((call.path, f"{owner}.{rest}"))
            if found is not None:
                return found
        local = self.bindings.get(call.path, {})
        for name in sorted(local, key=len, reverse=True):
            if callee == name or callee.startswith(f"{name}."):
                target, symbol = local[name]
                wanted = ".".join(part for part in (symbol, callee[len(name) + 1 :]) if part)
                return self.by_name.get((target, wanted)) if wanted else None
        return None

    def add_static(self, static: InitialEvidence) -> None:
        for index, finding in enumerate(static.diagnostics):
            node_id = f"diagnostic:{index}"
            self.nodes[node_id] = Node(
                node_id,
                "diagnostic",
                f"{finding.tool}:{finding.rule}",
                path=finding.path,
                line_start=finding.line,
                line_end=finding.line,
                status=finding.severity,
                detail=finding.message,
            )
            self.link(
                node_id,
                self.locate(finding.path, finding.line),
                "reports",
                SEVERITY_WEIGHTS.get(finding.severity, 0.25),
                (finding.line,),
            )
        frames = static.traceback_frames
        if not frames and static.exception is None:
            return
        node_id = "exception:traceback"
        self.nodes[node_id] = Node(node_id, "exception", static.exception or "traceback")
        for index, frame in enumerate(frames):
            # The innermost frame is where the exception was raised.
            weight = 1.0 if index == len(frames) - 1 else 0.5
            self.link(
                node_id, self.locate(frame.path, frame.line), "raised_in", weight, (frame.line,)
            )

    def add_coverage(self, coverage: CoverageEvidence) -> None:
        failing_with_coverage = 0
        for case in coverage.tests:
            node_id = f"test:{case.classname}::{case.name}"
            if node_id not in self.nodes:
                self.nodes[node_id] = Node(
                    node_id, "test", case.name, status=case.outcome, detail=case.message or ""
                )
            grouped: dict[str, set[int]] = {}
            for path, lines in case.covered:
                for line in lines:
                    grouped.setdefault(self.locate(path, line), set()).add(line)
            for target, lines in grouped.items():
                self.link(node_id, target, "covers", float(len(lines)), lines)
            if not case.is_failing:
                continue
            failing_with_coverage += 1 if case.covered else 0
            for index, (path, line) in enumerate(case.locations):
                # The last location of a failure report is where it was raised.
                weight = 1.0 if index == len(case.locations) - 1 else 0.5
                self.link(node_id, self.locate(path, line), "fails_at", weight, (line,))
        if failing_with_coverage == 0:
            return
        for item in coverage.spectrum:
            if item.failed <= 0:
                continue
            # Ochiai: lines run by many failing and few passing tests score high.
            score = item.failed / math.sqrt(failing_with_coverage * (item.failed + item.passed))
            target = self.locate(item.path, item.line)
            self.coverage_signal[target] = max(
                self.coverage_signal.get(target, 0.0), min(score, 1.0)
            )

    def add_hints(self, key: str, hints: Iterable[Hint]) -> None:
        for index, hint in enumerate(hints):
            if not isinstance(hint, Hint):
                raise TypeError("hints must be Hint objects")
            target = self.by_name.get((hint.path, hint.symbol)) if hint.symbol else None
            if target is None:
                target = self.locate(hint.path, hint.line)
            node_id = f"hint:{key}:{index}"
            self.nodes[node_id] = Node(
                node_id,
                "hint",
                key,
                path=hint.path,
                line_start=hint.line,
                line_end=hint.line,
                detail=hint.detail,
            )
            lines = () if hint.line is None else (hint.line,)
            self.link(node_id, target, "points_to", float(hint.weight), lines)

    def priors(self) -> tuple[Prior, ...]:
        signals: dict[str, dict[str, float]] = {}

        def note(node_id: str, name: str, value: float) -> None:
            if value > 0:
                found = signals.setdefault(node_id, {})
                found[name] = max(found.get(name, 0.0), min(value, 1.0))

        for node_id, value in self.coverage_signal.items():
            note(node_id, "coverage", value)
        for edge in self.edges.values():
            if edge.kind in _SIGNAL_OF_EDGE:
                note(edge.target, _SIGNAL_OF_EDGE[edge.kind], edge.weight)
        priors = []
        for node_id, found in signals.items():
            # Tests show where a defect surfaces; the prior is about the code under test.
            if self.nodes[node_id].status != ROLE_SOURCE:
                continue
            score = sum(weight * found.get(name, 0.0) for name, weight in PRIOR_WEIGHTS)
            priors.append(
                Prior(
                    node_id,
                    round(score, 6),
                    tuple((name, round(found[name], 6)) for name in _SIGNAL_NAMES if name in found),
                )
            )
        return tuple(sorted(priors, key=lambda prior: (-prior.score, prior.node)))


def build_evidence_graph(
    structure: RepositoryStructure,
    static: InitialEvidence,
    coverage: CoverageEvidence,
    *,
    hints: Mapping[str, Iterable[Hint]] | None = None,
    sources: Iterable[SourceStatus] = (),
) -> EvidenceGraph:
    """Join the evidence of S2, S3 and S5 into one graph.

    Empty evidence is not an error: the graph then simply has fewer nodes.
    Raises ValueError when the inputs describe different commits.
    """
    if not isinstance(structure, RepositoryStructure):
        raise TypeError("structure must be a RepositoryStructure")
    if not isinstance(static, InitialEvidence):
        raise TypeError("static must be an InitialEvidence")
    if not isinstance(coverage, CoverageEvidence):
        raise TypeError("coverage must be a CoverageEvidence")
    heads = {structure.head_commit, static.repository_head, coverage.repository_head}
    if len(heads) != 1:
        raise ValueError(f"The inputs describe different commits: {sorted(heads)}")

    builder = _Builder()
    builder.add_structure(structure)
    builder.add_static(static)
    builder.add_coverage(coverage)
    for key in sorted(hints or {}):
        builder.add_hints(key, (hints or {})[key])

    return EvidenceGraph(
        repository_head=structure.head_commit,
        nodes=tuple(builder.nodes[node_id] for node_id in sorted(builder.nodes)),
        edges=tuple(builder.edges[key] for key in sorted(builder.edges)),
        priors=builder.priors(),
        sources=tuple(sources),
        unresolved_calls=builder.unresolved_calls,
        external_imports=builder.external_imports,
    )
