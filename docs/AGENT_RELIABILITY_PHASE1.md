# Agent reliability: Phase 1 baseline

Date: 2026-12-10. Scope: diagnosis and reproducible offline acceptance contracts.

## Outcome

Eight behavioral defects reproduced against the current working tree. Production
code was not changed in this phase. The added tests use scripted provider responses
and temporary fixture files, so failures do not depend on model intelligence.
They establish runtime weaknesses, not the success rate of a real model.

The screenshot request was also evaluated with the installed local semantic encoder:

| Request | Route | Score | Margin |
| --- | --- | --- | --- |
| enhance the design of home page | uncertain | 0.390255 | 0.168357 |
| Fix the bug and run tests | workspace | 0.655814 | 0.407606 |
| Explain what CSS grid is | uncertain | 0.347362 | 0.067805 |
| ab isko improve karo | uncertain | 0.495400 | 0.151211 |

Encoder was available. These scores describe this checkout and local model assets.
The historical screenshot's provider, mode, prompts, and execution trace are not
available; its exact original execution cannot be proven. AR-01 reproduces the
matching failure with the measured uncertain route supplied deterministically and
an advice-only provider response. This is not a live provider reproduction.

## Current execution flow

`AgentPlanner.plan` -> command knowledge / query classification / command extraction
-> conversation triage or workspace prompt -> provider turn -> native or JSON tool
calls -> `resolve_tool_calls_turn` -> `WorkspaceToolExecutor` -> observations or
staged writes / privileged actions -> desktop approval -> result / continuation.
`AgentRun.accept` handles terminal responses and persisted completion status.

Important existing behavior: tool-less conversation can hand off to workspace
planning, and native tools already exist. The failure is unreliable handoff and
follow-through, rather than absence of tool implementations.

## Reproduced defects and acceptance criteria

Test file: `tests/test_agent_reliability_baseline.py`. IDs are stable across phases.

| ID | Priority / phase | Observed behavior | Required behavior |
| --- | --- | --- | --- |
| AR-01 | High / 4 | An uncertain homepage modification request accepts advice; zero tool-enabled turns. | Actionable workspace requests reach tool-enabled planning; advice alone must not satisfy implementation. Preserve genuine conversation and review-only requests. |
| AR-02 | High / 3 | Thirteen read calls produce only twelve results; `read_12` disappears. | Execute, defer, or explicitly reject every issued call; preserve call IDs and ordered effects across batches and approvals. |
| AR-03 | High / 3 | Repeated invalid Python reaches the last repair round and is returned as `code_write`. | Exhausted repair must return a failure/blocker, never an approvable invalid write. |
| AR-04 | High / 3 | A read plus invalid write in one batch, followed by `respond`, bypasses the syntax gate. | Every route returning staged writes must enforce the same validation gate. |
| AR-05 | High / 2 | `read_file(start_line='banana')` raises `ValueError` at the executor boundary. | Validate arguments and return a structured recoverable error; preserve task state. |
| AR-06 | High / 4 | `respond` saying provider unavailable / nothing changed persists `completed`. | Completion status must reflect task outcome, including blocked, failed, and cancelled; do not implement this solely by matching prose. |
| AR-07 | High / 3-4 | Write without an optional continuation flag ends the loop despite an explicit verification objective. | Preserve outstanding verification through approval and execution; avoid unnecessary continuation for genuinely complete single actions. |
| AR-08 | Medium / 5 | Gemini receives `messages` but neither tool-call ID nor result from them reaches the captured request. | Preserve canonical call/result history using the supported provider protocol. Validate each adapter against its actual SDK separately. |

AR-03 and AR-04 stop at the returned approval action: no invalid file was applied
to a user project. AR-08 is a captured transport test, not a claim that Gemini
receives no evidence at all: the loop also builds textual observation prompts.

Production locations: `ai/llm.py`, `ai/query_intent.py`, `ai/conversation.py`,
`ai/runtime/tool_loop.py`, `ai/workspace_tools.py`, `ai/agent_run.py`,
`ai/providers/gemini_adapter.py`.

## Existing baseline failures

Before adding tests, ran:

```powershell
python -m pytest tests/test_query_routing.py tests/test_native_tool_calling.py tests/test_unified_loop_phase1.py tests/test_agent_run.py tests/test_orbit_modes.py -q -p no:cacheprovider --basetemp .phase1_baseline_tmp
```

Pytest reported **16 failed, 67 passed, 35 subtests passed** in 26.81 seconds.
The 16 include failed subtests, not 16 independent test functions:

- One workspace-route subtest in `test_unknown_and_misclassified_knowledge_queries_get_small_prompt`.
- `test_workspace_handoff_reads_only_after_model_requests_workspace_reasoning`.
- Thirteen questions in `test_unseen_questions_use_one_small_answer_request_and_no_inspection`.
- `test_cd_outside_default_workspace_inspects_active_project_not_riftshell`.

The routing failures include assumptions that workspace-classified requests still
start with conversation triage. The existing uncommitted change in `ai/llm.py`
adds `route.kind != 'workspace'` to that fallback. This is a contract mismatch to
resolve with routing design, not a reason to blindly restore old behavior or weaken
tests. The active-directory test also demonstrates an accepted wrong-project
response in its scripted scenario. All were present before Phase 1 edits.

## Positive controls and verification

Added contracts: **3 passed, 8 xfailed**. The three controls verify deferred disk
writes until approval, unknown-tool recoverable errors, and workspace escape
blocking. Strict expected failures identify unresolved defects; they are not fixes
or green acceptance results. `--runxfail` produced **8 failed, 3 passed**, at the
documented failure points. Once a defect is fixed, remove its xfail marker; strict
mode makes an unexpected pass visible.

Additional existing suites:

```powershell
python -m pytest tests/test_safety.py tests/test_security_engine.py tests/test_workspace_agent.py tests/test_state_and_checkpoints.py tests/test_compaction_phase3.py -q --tb=short -p no:cacheprovider --basetemp .phase1_safety_tmp
```

Result: **49 passed, 45 subtests passed** in 7.94 seconds. This is focused
regression evidence, not full-suite or security-certification evidence.

Reproduce the new contracts (use a fresh temporary basename if necessary):

```powershell
python -m pytest tests/test_agent_reliability_baseline.py -q -rx --tb=short -p no:cacheprovider --basetemp .phase1_contract_tmp
python -m pytest tests/test_agent_reliability_baseline.py --runxfail -q --tb=short -p no:cacheprovider --basetemp .phase1_exposed_tmp
python -m ruff check tests/test_agent_reliability_baseline.py
```

New contract tests block socket connections and use fake credentials. No GUI,
browser, microphone, live provider, install, download, or packaging run was made.
The complete test suite was not run. Local Python is 3.13; CI specifies 3.12.

## Additional risks requiring later evaluation

- Prompt instructions mix legacy strict JSON/full-file replacement and native
  surgical tools. This is a source-level conflict, not a measured model failure.
- Tool-loop rounds are additionally capped by inspection passes. Agentic defaults
  compute 30 rounds despite 50 planning steps. These are different counters, so
  this is a budget-policy concern, not evidence that every task stops at 30 steps.
- Provider output truncation with partial tool arguments, retries after external
  state changes, cancellation during multi-call batches, and model fallback with
  pending calls need dedicated coverage in subsequent phases.
- Evaluation must measure completed task outcomes, false completion, unintended
  edits, recovery, approval continuity, and verification evidence. Provider response
  success and test-file counts are insufficient product metrics.

## Working-tree preservation and next work

Pre-existing edits were in `ai/llm.py`, `ai/prompt_builder.py`,
`ai/providers/gemini_adapter.py`, `ai/providers/groq_adapter.py`, and
`tests/test_orbit_modes.py`. They were read and preserved.

Phase 1 adds only this report and the contract test file. Temporary test fixture
directories are disposable. No fixes are claimed in this phase.

Phase 2 starts with tool-boundary validation and consistent error/result contracts
(AR-05), expanding to malformed paths, ranges, booleans, edit arguments, and shell
results while preserving workspace and approval behavior. Phase 3 addresses batch
integrity, validation gates, and continuation. Phase 4 resolves routing and outcome
state, Phase 5 provider protocol consistency, and Phase 6 real task evaluations.
