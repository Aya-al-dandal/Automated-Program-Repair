# S8 - Evidence Graph Construction

**Owner:** Rawaa. **Branch:** `feature/rawaa`.
**Code:** `src/apr/stages/s8_evidence_graph.py` (stage), `src/apr/repository/evidence_graph.py` (graph model and builder).
**Tests:** `tests/unit/stages/test_s8_evidence_graph.py` (includes the S1-S8 data-flow test).

There was no earlier S8 code on any branch; the stage is new.

## What the stage does

The project report defines S8 as: inputs S2, S3, S5, S6 and optionally S7, output "typed evidence graph (ranking prior)". S8 joins the evidence of the earlier stages into one directed graph and adds a prior per code location. It reads and runs nothing of the inspected repository.

## Inputs

| Input | Required | Use |
|---|---|---|
| `S2.repository_structure.json` | yes | files, symbols, imports, calls, syntax errors |
| `S3.initial_evidence.json` | yes | diagnostics, traceback frames, exception |
| `S5.coverage_evidence.json` | yes | tests, covered lines, failure locations, spectrum |
| any other input (S6, S7) | no | only through a registered contributor, see below |

A missing required input is a `PermanentStageError`. Empty evidence is not an error: the graph then has fewer nodes, and `sources` says which input was empty.

## Output

One artefact `evidence_graph.json` (`application/json`), input key for dependants `S8.evidence_graph.json`, read with `decode_graph`.

| Field | Content |
|---|---|
| `schema_version` | 1 |
| `repository_head` | HEAD commit shared by all inputs |
| `nodes` | `id`, `kind`, `label`, `path`, `line_start`, `line_end`, `status`, `detail` |
| `edges` | `source`, `target`, `kind`, `weight`, `lines` |
| `priors` | `node`, `score` (0 to 1), `signals`; sorted by score |
| `sources` | per input: `key`, `status` (`used`, `empty`, `not_integrated`, `missing`), `detail` |
| `unresolved_calls`, `external_imports` | calls and imports that lead to nothing in the repository |
| `counts` | nodes and edges per kind |

### Node kinds

| Kind | Id | `status` |
|---|---|---|
| `file` | `file:<path>` | `source` or `test` |
| `symbol` | `symbol:<path>::<qualified name>` (a second definition of the same name gets `@<line>`) | `source` or `test` |
| `test` | `test:<classname>::<name>` | test outcome |
| `diagnostic` | `diagnostic:<n>`, `diagnostic:parse:<n>` | severity |
| `exception` | `exception:traceback` | |
| `hint` | `hint:<input key>:<n>` | |

### Edge kinds

| Kind | From, to | Weight |
|---|---|---|
| `contains` | file or class to symbol | 1 |
| `imports` | file to file | 1 |
| `calls` | symbol or file to symbol | 1 |
| `covers` | test to symbol or file | number of executed lines |
| `fails_at` | failing test to symbol or file | 1 for the raising location, 0.5 for the others |
| `reports` | diagnostic to symbol or file | error 1, warning 0.5, information 0.25 |
| `raised_in` | exception to symbol or file | 1 for the innermost frame, 0.5 for the others |
| `points_to` | hint to symbol or file | weight of the hint |

Evidence about a line is attached to the innermost symbol that holds the line, otherwise to the file.

### Prior

For every symbol or file of the code under test that some evidence points at:

```text
score = 0.40 * coverage + 0.25 * failure + 0.15 * traceback + 0.10 * static + 0.10 * hint
```

`coverage` is the highest Ochiai value of its lines (failing tests on the line divided by the root of failing tests times all tests on the line); the other signals are the highest weight of the matching incoming edge. Test code gets no prior. The prior summarises the evidence; ranking and choosing locations stay with bug localisation (S9).

## S6 and S7

No branch contains S6 or S7, so their artefact formats are not defined. S8 therefore does not parse them. Instead the stage takes `contributors`: a mapping from an input key to a function that turns the artefact bytes into `Hint` objects (path, optional line or symbol, detail, weight).

```python
stage = EvidenceGraphStage(
    artefact_store=store,
    contributors={"S6.<name>": hints_from_defect_description},
)
```

An input without a contributor is listed in `sources` as `not_integrated` and is not read. A contributor that raises `ValueError`, `KeyError` or `TypeError` fails the stage with a `PermanentStageError`.

## Graph tooling

The project has no runtime dependencies, so no graph library is used. The graph is held in dictionaries and published as node and edge lists, which any graph library can load. `EvidenceGraph` offers `node`, `edges_from`, `edges_to` and `counts`.

## Errors

| Situation | Exception |
|---|---|
| required input missing, invalid, not in the store, or rejected by the store | `PermanentStageError` |
| inputs describe different commits | `PermanentStageError` |
| contributor rejects its input or returns something other than hints | `PermanentStageError` |
| store read or write fails with `OSError` | `TransientStageError` |

## Verified data flow S1 to S8

`test_full_chain_from_s1_to_s8_on_a_repository_with_a_defect` runs the real stages S1 to S5 and S8 on a small repository with a division defect, with an opaque S6 artefact. It checks that the defective function `div` has the highest prior (0.65, from coverage and failure location), that the correct function `add` has none, that the failing test covers, fails at and calls `div`, and that every path in the graph is a file of the S1 manifest.

## Limits

1. Calls are resolved by name: same file, `self` and `cls` methods, and names bound by an import of a repository file. Calls through objects and relative imports are not resolved and are counted in `unresolved_calls` and `external_imports`.
2. The weights of the prior are fixed constants chosen for a transparent start; they are not tuned on data.
3. Until S6 and S7 exist and a contributor is registered, their evidence is not part of the graph.

## Running the tests

```powershell
python -m pytest tests/unit/repository tests/unit/stages -q
```
