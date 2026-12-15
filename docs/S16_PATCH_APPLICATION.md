# S16 - Patch Application

Owner: Rawaa. Code: `src/apr/repository/patch_application.py` (logic) and
`src/apr/stages/s16_patch_application.py` (stage adapter). Tests:
`tests/unit/stages/test_s16_patch_application.py`.

## Purpose

S16 applies the candidate patch of S15 to a clean copy of the repository
(FR14) and publishes the patched clean copy for S17. The checkout of the job
is only read: the patch is applied in memory, so it is applied completely or
not at all and there is nothing to roll back in the repository.

## Input

| Key | Producer | Content |
|---|---|---|
| `S15.candidate_patch.json` | S15 | the candidate patch |

**The S15 format is a proposal, not an agreement.** No branch contains S15
yet. S16 therefore takes the input key and a decoder as constructor
arguments (`patch_input_key`, `patch_decoder`). The defaults read this
document:

```json
{"schema_version": 1, "repository_head": "<commit or null>", "diff": "<unified diff>"}
```

`diff` is a unified diff as written by `git diff` or `diff -u`.
`repository_head` is optional; when present it must equal the commit of the
checkout, otherwise the stage fails permanently. When the S15 owner fixes the
format, only the two constructor arguments change. The shared contract
requires the input key to be `<StageId>.<artefact name>`.

The stage also needs the `repository_locator` that S1 uses (job id to
checkout path). The job input is still not defined in the shared contracts.

## Outputs

| Artefact | Media type | When |
|---|---|---|
| `patch_application.json` | `application/json` | always (first output) |
| `patched_copy.tar` | `application/x-tar` | only when the patch was applied |

`patch_application.json` (schema version 1): `repository_head`, `status`
(`applied` or `rejected`), `reason`, `detail`, `patch_sha256`, `changes`
(per file: `path`, `action` = `modified`/`created`/`deleted`,
`sha256_before`, `sha256_after`, `added`, `removed`, `hunks`, `offset`),
`copy_sha256`, `copy_files`, `repository_dirty`.

`patched_copy.tar` holds every file of the inspected checkout after the
patch, as regular files only. Its bytes depend only on the files, so equal
inputs give equal artefacts. The copy is stored before the outcome, so a
published outcome never names a copy that does not exist.

A patch that cannot be applied is a result, not a stage failure: the stage
succeeds with `status = rejected` and no copy. S16 emits no signal; the
repair loop belongs to S17.

## Safety and validation

- Paths must be relative, stay inside the checkout and outside `.git`;
  absolute paths, `..`, backslashes and drive letters are rejected.
- Only files listed by the inspection can be modified or deleted; each file
  is read again and its SHA-256 is compared with the inspection.
- A hunk is applied at its stated line, or at the only place where its
  context matches. No fuzzy matching: a mismatch or an ambiguous context
  rejects the whole patch.
- Changed Python files must parse (`ast.parse`); no repository code is
  imported or run.
- Limits: patch 1 MB, 100 files, 2 MB per file.
- Renames, copies, mode changes and binary patches are rejected.

Rejection reasons (closed set): `empty_patch`, `malformed_patch`,
`unsupported_patch`, `unsafe_path`, `duplicate_file`, `missing_file`,
`file_exists`, `not_text`, `context_mismatch`, `ambiguous_context`,
`syntax_error`, `too_large`.

## Rollback

- Repository: never written, so a rejected or failed run leaves it as it was.
- `extract_copy(archive, destination)` is the helper for whoever unpacks the
  copy (S17 or the sandbox). It checks the whole archive first, writes into
  `<destination>.partial`, renames it only when every file was written and
  removes the partial directory on any failure. It never writes into an
  existing directory.

## Errors

| Situation | Error |
|---|---|
| input missing, not in the store, malformed, wrong schema version | `PermanentStageError` |
| patch written for another commit | `PermanentStageError` |
| repository unknown, or a file changed since the inspection | `PermanentStageError` |
| store read or write fails with `OSError`, Git cannot start or times out | `TransientStageError` |

## Open integration points

- S15 (not implemented in any branch): confirm artefact name and format.
- S17 (not implemented): confirm that it reads `patch_application.json` and
  `patched_copy.tar`, and who unpacks the copy.
- Docker sandbox (not implemented): the project report lists S16 among the
  sandbox stages. S16 runs no repository code, but it reads the checkout on
  the host through `repository_locator`.
- The orchestrator does not construct this stage yet.

## Known limits

- Text files in UTF-8 only; a file with mixed line endings is normalised to
  CRLF when it is patched.
- Git writes no hunks for an empty file, so creating or deleting an empty
  file is reported as `malformed_patch`.
- A path that starts with `a/` or `b/` loses that prefix, as in Git diffs.
- Ruff reports style findings in these files (TRY004, S102 in the test,
  UP035, I001); they are not fixed.
