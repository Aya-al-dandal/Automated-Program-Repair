# R A W A A — Implementation Notes

## Ownership and scope

This branch contains implementation work for the responsibilities assigned to Rawaa:
repository input and preparation, repository structure analysis, static-analysis evidence,
test discovery and execution, coverage evidence, evidence-graph construction, and patch
application. These internal responsibility labels are not replacements for the project's
official pipeline stage identifiers.

The implementation must remain compatible with the shared contracts in
\`src/apr/contracts/\`. In particular, stages use \`StageContext\`, \`StageResult\`,
\`ArtefactRef\`, and the injected \`ArtefactStore\`; they raise the agreed stage exceptions for
technical failures. A component must not invoke another pipeline stage or control pipeline
loops.

## Responsibility-to-project mapping

| Rawaa responsibility | Scope in this branch | Relationship to official pipeline |
|---|---|---|
| S1 — Repository Input and Preparation | Validate and inspect a local Git checkout without executing its code | Supports official S0 intake and later evidence collection |
| S2 — Repository Structure Analysis | Parse Python modules with AST; collect symbols, imports, and calls | Supports official S2 localization/retrieval |
| S3 — Static Analysis and Initial Evidence | Planned next: structured Ruff/Pyright/traceback evidence | Supports official S1 evidence collection |
| S4 — Test Discovery and Execution | Planned next: isolated test discovery/execution boundary | Supports official S1 evidence and official S4 reproduction-test workflow |
| S5 — Coverage and Execution Evidence | Planned next: coverage and baseline evidence | Supports official S1 evidence and official S6 verification |
| S8 — Evidence Graph Construction | Planned: repository/evidence graph with provenance | Supports official S2 localization and retrieval |
| S16 — Patch Application | Planned: constrained patch application behind agreed boundaries | Supports official S5 patch generation and official S6 verification |

The project pipeline remains the fixed official sequence S0–S7 with bounded feedback loops.
The internal Rawaa labels above describe team ownership only.

## Implemented in this branch

### Repository intake

\`apr.repository.intake.inspect_repository\` performs read-only inspection of a local Git
checkout. It records HEAD, dirty state, tracked and non-ignored untracked files, file sizes,
and SHA-256 hashes. It rejects unsafe paths, symlinks, excessive file counts, and oversized
files. It does not execute repository code.

### Repository structure analysis

\`apr.repository.structure.analyze_repository_structure\` parses only Python files listed by
the intake inspection. It collects module paths, classes, functions, imports, and call
references. Syntax/encoding failures are returned as structured parse-failure records, so
one malformed Python file does not prevent analysis of other files. The analyzer uses
\`ast.parse\`; it does not import or execute inspected code.

## Testing

Run the repository unit tests from the project root:

\`\`\`powershell
python -m pip install -e ".[dev]"
python -m pytest tests/unit/repository -q
\`\`\`

Tests are designed to use fake Git commands and temporary files. They do not require Docker,
network access, RabbitMQ, or Celery.

---

**R A W A A**
