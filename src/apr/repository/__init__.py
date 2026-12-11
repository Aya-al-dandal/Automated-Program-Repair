"""Repository preparation, structure analysis, and evidence services."""

from apr.repository.intake import RepositoryFile, RepositoryInspection, inspect_repository
from apr.repository.structure import (
    CallReference, ImportReference, ParseFailure, RepositoryStructure,
    SymbolDefinition, analyze_repository_structure,
)
from apr.repository.evidence import (
    Diagnostic, InitialEvidence, TracebackFrame, build_initial_evidence,
    parse_pyright_json, parse_ruff_json, parse_traceback_frames,
)

__all__ = [
    "CallReference", "Diagnostic", "ImportReference", "InitialEvidence",
    "ParseFailure", "RepositoryFile", "RepositoryInspection",
    "RepositoryStructure", "SymbolDefinition", "TracebackFrame",
    "analyze_repository_structure", "build_initial_evidence", "inspect_repository",
    "parse_pyright_json", "parse_ruff_json", "parse_traceback_frames",
]
