"""Repository preparation and static structure-analysis services."""

from apr.repository.intake import RepositoryFile, RepositoryInspection, inspect_repository
from apr.repository.structure import (
    CallReference,
    ImportReference,
    ParseFailure,
    RepositoryStructure,
    SymbolDefinition,
    analyze_repository_structure,
)

__all__ = [
    "CallReference",
    "ImportReference",
    "ParseFailure",
    "RepositoryFile",
    "RepositoryInspection",
    "RepositoryStructure",
    "SymbolDefinition",
    "analyze_repository_structure",
    "inspect_repository",
]
