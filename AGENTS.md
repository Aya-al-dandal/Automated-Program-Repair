# Agent Instructions — Automated Program Repair

## 1. Project Overview

This repository implements an Automated Program Repair and Test Generation system.
The initial target programming language is Python.

The system processes a submitted repository and defect description, collects
evidence, localizes likely defect locations, retrieves relevant context,
generates tests and repair patches, and validates the proposed repair.

Follow the approved project design and existing contracts. Do not redesign the
pipeline or introduce new stages without explicit team approval.

## 2. Source of Truth

Before making changes:

1. Inspect the relevant source files, tests, interfaces, and documentation.
2. Read the project design document when a task concerns pipeline architecture.
3. Treat existing contracts and approved design decisions as authoritative.
4. If requirements conflict or are unclear, explain the conflict and ask before
   changing interfaces or architecture.
5. Do not assume that an empty package means its implementation should be
   invented freely.

Do not fabricate completed functionality, test results, or evidence.

## 3. Pipeline Architecture

The approved pipeline is organized as follows:

### Evidence Collection
- S1: Repository Input and Preparation
- S2: Repository Structure Analysis
- S3: Static Analysis and Initial Evidence Collection
- S4: Test Discovery and Execution
- S5: Coverage and Execution Evidence Collection
- S6: Defect Description and Evidence Processing
- S7: Git/GitHub History and Platform Evidence Ingestion (optional)
- S8: Evidence Graph Construction

### Context Processing and Generation
- S9: Bug Localization
- S10: Repair Context Retrieval
- S11: Semantic Code Understanding
- S12: Context Ranking, Fusion and Packing
- S13: Test Generation
- S14: Baseline Test Execution on the Original Code
- S15: Patch Generation

### Repair Validation
- S16: Patch Application
- S17: Repair Validation
- S18.1: Instance Verdict

### External Evaluation
- S18.2: External Scoring and Results Reporting

S18.2 is kept outside the core pipeline stages because external scoring may
depend on hidden gold tests.

Docker sandboxing is an execution boundary around stages that run repository
or generated code. It is not an additional pipeline stage.

## 4. Architecture and Design Constraints

- Preserve the separation between the three core pipeline groups and external
  evaluation.
- Preserve the approved stage identifiers and responsibilities.
- Keep stage inputs, outputs, and contracts explicit.
- Do not make one stage silently take over another stage's responsibility.
- Preserve the evidence graph as structured evidence; rankings are priorities,
  not proof of causality.
- Keep deterministic semantic analysis separate from optional LLM-based
  interpretation.
- Respect the context budget when retrieving and packing code context.
- Generated tests executed against the original code must retain their
  appropriate trust classification.
- Do not treat a passing existing test suite as proof that a repair is correct.
- Keep repair and localization feedback loops bounded. The approved design
  limits these loops to a maximum of three iterations.
- Preserve the distinction between internal validation and external scoring.

## 5. Team Ownership and Collaboration

Respect the agreed division of responsibilities.

### Aya — Orchestration Backbone
Responsible for:
- Orchestrator and stage ordering/dependencies.
- Parallel stage execution and coordination.
- Jobs, job states, retries, and bounded feedback loops.
- Task Store and Artefact Store integration.
- Celery/RabbitMQ worker integration.
- Connecting stages and integration tests.
- S18.1 Instance Verdict.
- Overall integration and orchestration contracts.

### Ruaa — Evidence Collection
Responsible for:
- S1 through S5.
- S8 Evidence Graph Construction.
- S16 Patch Application.
- Their stage contracts, implementation, and tests.

### Shaima — Context Processing and Generation
Responsible for:
- S6 and S7.
- S9 through S15.
- Their stage contracts, implementation, and tests.

### Shared Responsibilities
- S17 Repair Validation.
- S18.2 External Scoring and Results Reporting.

Do not modify another team member's owned implementation, overwrite their
work, or change their stage contracts without coordination and approval.
Cross-stage integration must be coordinated through agreed interfaces.

## 6. Mandatory Test-Driven Development (TDD)

TDD is mandatory for every new behavior and every bug fix.

Follow this cycle in order:

### RED
1. Write a test describing the required behavior before implementing it.
2. Include relevant normal, boundary, invalid-input, and failure cases.
3. Run the test and confirm that it fails for the expected reason.
4. Do not proceed if the test fails because of an unrelated setup or import error.

### GREEN
1. Implement the smallest correct change that satisfies the test.
2. Run the new test.
3. Run relevant existing tests to detect regressions.
4. Do not weaken, delete, skip, or loosen tests just to obtain a passing result.

### REFACTOR
1. Improve structure and readability without changing behavior.
2. Keep public contracts and stage boundaries intact.
3. Re-run the relevant tests after refactoring.
4. Run the broader test suite when practical.

Never claim to have followed TDD unless the RED failure was observed before the
implementation and the subsequent GREEN result was verified.

## 7. Test Quality Requirements

Tests must verify behavior, not merely implementation details.

Where relevant, cover:
- Expected successful behavior.
- Boundary and edge cases.
- Empty, malformed, missing, and invalid inputs.
- Exceptions and failure handling.
- State transitions and invalid transitions.
- Repeated calls and idempotency where required.
- Concurrency, race conditions, and lease/fencing behavior where relevant.
- Persistence and recovery behavior where relevant.
- Integration between stages and contract compatibility.
- Security constraints and untrusted input handling.
- Regression cases for previously discovered bugs.

Use isolated unit tests for individual components and integration tests for
interactions across components. Mock external systems only when isolation is
appropriate; do not replace all meaningful integration coverage with mocks.

Do not use arbitrary coverage percentages as a substitute for meaningful
assertions. Do not write tests that merely repeat the implementation logic.

## 8. Coding and Change Management

- Follow the existing project style, naming, typing, and dependency conventions.
- Prefer small, focused, reviewable changes.
- Avoid unnecessary dependencies and unrelated refactoring.
- Do not silently change public APIs, schemas, identifiers, or serialized data.
- Preserve backward compatibility unless a breaking change is explicitly approved.
- Add or update documentation when behavior or contracts change.
- Do not generate placeholder implementations that appear complete.
- Clearly identify assumptions, limitations, and unfinished work.
- Never overwrite user or teammate changes.

Before editing, inspect `git status` and the current branch.
Do not discard, reset, clean, commit, push, merge, or rebase unless explicitly
authorized by the user.

## 9. Security and Execution Safety

Repository contents, issue descriptions, generated tests, and generated patches
are untrusted input.

- Never execute submitted or generated code on the host outside the approved
  sandbox.
- Use the approved isolated execution boundary for repository code.
- Apply resource limits and least privilege.
- Do not expose secrets, credentials, environment variables, or private data
  to submitted code or generated prompts.
- Keep network access disabled in sandboxed execution unless explicitly
  approved for a justified requirement.
- Treat GitHub access as read-only unless a specific write action is approved.
- Validate file paths and prevent path traversal.
- Do not trust generated tests or patches merely because they were produced
  by an LLM.

## 10. Required Workflow for Every Task

Before coding:
1. Restate the requested behavior and identify the responsible stage/component.
2. Inspect relevant contracts, implementation, tests, and Git status.
3. Identify affected interfaces and possible cross-team dependencies.
4. Present a concise implementation and testing plan when the change is
   architectural or spans multiple files.

During coding:
1. Follow mandatory RED → GREEN → REFACTOR.
2. Keep changes within the task's scope and ownership.
3. Preserve stage boundaries and contracts.
4. Report blockers instead of silently making architectural assumptions.

After coding:
1. Run the new tests and relevant regression tests.
2. Report the exact commands executed and their actual results.
3. Summarize changed files and any contract changes.
4. State remaining limitations and tests that were not run.
5. Do not claim completion when required tests have not passed.

## 11. Communication

Explain significant design decisions and trade-offs.
Distinguish clearly between:
- Requirements explicitly stated in the approved design.
- Existing implemented behavior.
- Proposed engineering choices.
- Assumptions that still require team or supervisor approval.

When uncertain, ask rather than inventing requirements.

### TDD Evidence and Reporting

For every task that changes behavior, provide verifiable evidence for each
TDD phase in the final task report:

- RED: Identify the test and show its actual failing result before implementation.
- GREEN: Identify the implementation change and show the test's actual passing result.
- REFACTOR: Describe the refactoring performed, if any, and show the relevant
  tests passing again.

If a phase was not performed, state that explicitly. Never fabricate test
output or claim that a test was run when it was not.
