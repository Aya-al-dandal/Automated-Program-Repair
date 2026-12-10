# Rawaa implementation notes

## Scope and ownership

This branch implements the responsibilities assigned to Rawaa: repository
input/preparation, repository structure analysis, static analysis evidence,
existing-test discovery/execution, coverage evidence, evidence-graph
construction, and patch application.

The S1/S2/S3/S4/S5/S8/S16 labels in the team task distribution are ownership
labels, not a replacement for official pipeline numbering. The requirements
document describes the official pipeline as S0-S7, while the repository has a
separate internal stage registry. This branch starts with reusable services
and does not register a stage or change shared orchestration contracts without
an agreed integration interface.

## Implemented in this change

The function apr.repository.intake.inspect_repository() performs bounded,
read-only inspection of a local Git checkout. It records the canonical
repository root, current HEAD, working-tree state, tracked and non-ignored
untracked files, file sizes, and SHA-256 digests. It identifies Python files.

Safety limits reject excessive file counts and oversized files. Symlinks and
paths resolving outside the checkout are rejected. Repository source files
are never executed.

## Inputs and outputs

Input: local repository-root path, optional file-count and per-file-size
limits, and an injectable Git command runner for deterministic unit tests.

Output: immutable RepositoryInspection and RepositoryFile records. Technical
errors use the existing PermanentStageError and TransientStageError types.
No shared contract is modified.

## Next implementation slices

1. Repository structure: Python AST inventory, module/import relationships,
   symbols, and call edges with source locations.
2. Static evidence: normalized Ruff/Pyright findings with tool/rule/line
   provenance; tool execution behind an injectable runner.
3. Existing tests: pytest discovery and execution result parsing, separate
   from generated tests.
4. Coverage: line/branch summary tied to the exact repository revision/test run.
5. Evidence graph: typed nodes/edges retaining evidence identifiers/provenance.
6. Patch application: constrained function-level patching with pre/post
   validation. Integration with the team's S15/S17 boundary must be agreed
   before connecting it to the shared pipeline.

## Local verification

    python -m pip install -e ".[dev]"
    python -m pytest tests/unit/repository -q

The GitHub branch update does not execute Python tests. Record actual local
pytest output before describing this implementation as test-passing.

---

**R A W A A**
