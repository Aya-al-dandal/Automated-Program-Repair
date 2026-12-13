# S2 - Repository Structure Analysis

**Owner:** Rawaa. **Branch:** `feature/rawaa`.
**Code:** `src/apr/stages/s2_repository_structure.py` (stage) and `src/apr/repository/structure.py` (analysis).
**Tests:** `tests/unit/stages/test_s2_repository_structure.py` and `tests/unit/repository/test_structure.py`.

## What the stage does

S2 parses the Python files listed in the S1 manifest with `ast` and publishes the repository structure. Repository code is never imported or executed.

## Input

| Input | Source |
|---|---|
| `S1.repository_manifest.json` | `StageContext.inputs` (S2 depends only on S1 in the default pipeline). Read with `decode_manifest`. |
| `ArtefactStore` | Constructor. |

## Output

One artefact `repository_structure.json` (`application/json`), input key for dependants `S2.repository_structure.json`, read with `decode_structure`.

Fields: `schema_version` (1), `root`, `head_commit`, `modules` (paths of parsed files), `symbols` (`path`, `qualified_name`, `kind` = `class` / `function` / `async_function`, `line_start`, `line_end`), `imports` (`path`, `line`, `module`, `imported_name`, `alias`), `calls` (`path`, `line`, `caller`, `callee`), `parse_failures` (`path`, `line`, `column`, `message`), and a count for each list.

All lists are sorted and the JSON keys are sorted, so the output is the same for the same checkout.

## Behaviour

- A file with a syntax error, an unknown encoding, undecodable bytes, null bytes or too deep nesting is recorded in `parse_failures`; the other files are still analysed.
- The encoding declaration of a file is honoured (`ast.parse` on bytes).
- Calls made by decorators belong to the enclosing scope, not to the decorated function.
- Methods have kind `function`; the class is visible in `qualified_name`.
- Call targets are names as written in the source. They are not resolved to definitions.

## Errors

| Situation | Exception |
|---|---|
| Input missing, manifest invalid, manifest not in the store, reference rejected by the store | `PermanentStageError` |
| Checkout root or a listed file no longer exists | `PermanentStageError` |
| A file no longer matches the SHA-256 recorded by S1 | `PermanentStageError` |
| Store or file read/write fails with `OSError` | `TransientStageError` |

## Compatibility

- **S1:** consumes the S1 manifest unchanged; verified by tests that run S1 and then S2 on the same checkout, with the in-memory and the filesystem artefact store.
- **S3 / S8:** `decode_structure` returns the `RepositoryStructure` dataclass. A test builds an S3 `StageContext` from the S2 output.

## Open points for the team (not changed here)

1. S2 needs the checkout at the absolute path stored in the S1 manifest (see the S1 document).
2. S2 imports the manifest codec from the S1 stage module. If the team wants stage modules to be independent, the codec should move to a shared place by agreement.

## Running the tests

```powershell
python -m pytest tests/unit/repository tests/unit/stages -q
```
