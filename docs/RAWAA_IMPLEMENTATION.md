# R A W A A — Implementation Notes

## Ownership and scope

This branch implements Rawaa's assigned repository/evidence responsibilities. Internal team labels are not replacements for the official project pipeline identifiers.

Shared stage contracts live in \`src/apr/contracts/\`. Stages use the implemented context/result/artefact/store contracts; components do not call other stages or control loops. Repository source is inspected statically and is never imported or executed by these utilities.

## Responsibility-to-project mapping

| Rawaa responsibility | Scope | Official pipeline relationship |
|---|---|---|
| S1 — Repository Input and Preparation | Read-only local Git checkout inspection, HEAD, dirty state, file inventory and hashes | Supports S0 intake and evidence collection |
| S2 — Repository Structure Analysis | Python AST modules, symbols, imports and calls | Supports S2 localization/retrieval |
| S3 — Static Analysis and Initial Evidence | Normalize Ruff/Pyright JSON and traceback frames with provenance | Supports S1 evidence collection |
| S4 — Test Discovery and Execution | Next implementation increment | Existing-test evidence and official S4 workflow |
| S5 — Coverage and Execution Evidence | Next implementation increment | S1 evidence and S6 verification |
| S8 — Evidence Graph Construction | Next implementation increment | S2 localization/retrieval |
| S16 — Patch Application | Next implementation increment; coordinate interface before integration | S5 patch generation and S6 verification |

The official project pipeline remains S0–S7, with bounded feedback loops. Team labels above describe ownership only.

## Implemented utilities

### S1 repository intake

\`apr.repository.intake.inspect_repository\` inspects a local checkout without executing repository code. It records HEAD, dirty state, tracked and non-ignored untracked files, sizes, and SHA-256 hashes. Unsafe paths, symlinks, excessive file counts, and oversized files are rejected.

### S2 repository structure

\`apr.repository.structure.analyze_repository_structure\` parses Python files from an intake snapshot using \`ast.parse\`. It collects modules, classes, functions, imports, and call references. Syntax/decoding failures are returned as data; inspected code is not imported or executed.

### S3 initial evidence

\`apr.repository.evidence\` normalizes existing Ruff JSON and Pyright \`--outputjson\` results into immutable diagnostic records. It also extracts traceback frames located inside the inspected checkout. Each diagnostic records its tool/source, rule, severity, file, line, and column. The parser does not launch tools; callers supply captured output, keeping execution policy and sandboxing outside this pure normalization layer.

## Local validation

\`\`\`powershell
python -m pip install -e ".[dev]"
python -m pytest tests/unit/repository -q
\`\`\`

Unit tests use fake Git responses and temporary files. They do not require Docker, network access, RabbitMQ, or Celery. Tests have not been claimed as passing until run in the developer's environment.

---

**R A W A A**
