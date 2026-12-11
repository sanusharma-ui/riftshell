# Phase 3: execution-loop reliability

Date: 2026-12-11. Scope: native/JSON tool-loop batches, staged-write validation,
approval continuation, failure handling, cancellation, and persistent loop budgets.

## Changes

### Complete batches and ordered execution

The loop no longer slices model calls to the first twelve. Every emitted call is
executed, preserved across approval, or explicitly reported as not executed after
an earlier failure. Tests exercise a sixteen-call batch with a privileged first
action and fifteen subsequent reads, preserving all call/result IDs in order.

An in-loop tool error stops the rest of its batch and returns explicit skipped
results, so the model must replan dependent work. Repeating the same failed call
cannot turn its duplicate guard into a successful prerequisite for later edits.
Unexpected executor exceptions stop the task with an unknown-outcome warning;
the loop does not blindly retry a possibly executed effect.

### Shared write validation

All native-loop staged-write proposals pass through one final validation path.
Syntax errors block proposals on the final round, after a mixed read/write batch,
and when a model tries to finish without repairing its staged content. A validator
exception also blocks the proposal. Provider failure leaves the task incomplete
instead of returning unvalidated staged files.

The existing validator checks Python, JSON, CSS and HTML as implemented by
`WorkspaceToolExecutor.validate_staged_changes`; this is not a full compiler or
functional correctness check for every language. AST/cross-file warnings get a
repair opportunity and remain visible on the final review if unresolved. They
remain advisory; deterministic syntax errors are blocking.

Legacy `shell` and `code_write` action envelopes returned inside an already active
tool loop are converted into tool calls and use the same staging and approval
path. Routing of the initial legacy request outside that loop remains separate.

### Approval and actual execution results

Native tool effects and approved writes always return their real result to the
loop, even when the model omitted `continue_after_result`. This preserves pending
verification and gives the model a chance to finish a complete single action with
an evidence-based summary. It does not authorize additional actions, force tests
for every edit, or change the direct shell-command path.

Commands, diagnostics, background operations, browser/web observations and MCP
calls queued after staged edits wait until the write has been reviewed and applied.
They cannot verify the old disk contents as if the edit already existed. Deferred
calls survive a syntax-repair turn and execute after a successful reviewed write.

Failed writes clear the stale in-memory proposal; subsequent inspection sees real
disk content. Failed effects discard queued dependents and ask the model to replan.
Explicit denial/cancellation stops without another provider request. A changed
directory/workspace or mismatched action result stops continuation. The planner
also stops instead of replanning the old task in a newly selected directory.

### Cancellation, replay and budgets

- Cancellation is checked between calls, before requesting another model turn, and
  before proposing writes. An already executing external action may finish.
- Suspension state is consumed once. Replaying an old result neither repeats its
  queue nor clears a newer pending action.
- Round count and duplicate/failure guards survive approval suspension. Successful
  effects advance the workspace version, allowing fresh inspection/verification.
- The loop respects the selected `max_steps`; it no longer forces at least four
  rounds or derives an additional ceiling from `inspection_passes`. Resuming the
  unprocessed tail of an existing batch does not count it as a new model turn.
  The planner's existing provider-call budget remains enforced independently.
- A provider continuation exception is reported once, without the previous broad
  `TypeError` retry that could send a second request for an internal provider bug.

## Regression status

Removed expected-failure markers for:

| ID | Fixed behavior |
| --- | --- |
| AR-02 | All calls survive large batches and approval suspension. |
| AR-03 | Last-round syntax failures cannot become write proposals. |
| AR-04 | Mixed read/write batches use the same validation gate. |
| AR-07 | Write results resume the loop even without a model continuation flag. |

AR-05 remains fixed from Phase 2. AR-01 (routing to advice), AR-06 (persisted
completion semantics), and AR-08 (Gemini canonical history) remain strict expected
failures for Phases 4/5. Phase 3 preserves the verification opportunity; it does not
yet guarantee that a weak model will choose all necessary checks or that persisted
task status correctly distinguishes every incomplete response.

New tests: `tests/test_execution_loop_reliability.py`. They use scripted providers,
temporary fixtures, real reviewed fixture writes, and blocked socket connections.
Coverage includes failure/denial/cancellation, single-use resume, scope changes,
large queues, actual disk verification after repair, malformed argument containers,
legacy-envelope validation, duplicate failed calls, and limits across approvals.

## Validation

Broader run:

```powershell
$env:QT_QPA_PLATFORM='offscreen'
python -m pytest tests/test_execution_loop_reliability.py tests/test_agent_reliability_baseline.py tests/test_unified_loop_phase1.py tests/test_compaction_phase3.py tests/test_toolkit_phase2.py tests/test_tool_contracts.py tests/test_agent_run.py tests/test_native_tool_calling.py tests/test_safety.py tests/test_security_engine.py tests/test_workspace_agent.py tests/test_state_and_checkpoints.py tests/test_mcp_client.py tests/test_provider_runtime.py -q --tb=short -p no:cacheprovider --basetemp .phase3_verified_tmp
```

Result: **224 passed, 1 failed, 2 skipped, 3 xfailed, 51 subtests passed** in
43.13 seconds. The failure is the previously documented
`ActiveDirectoryAndLocalLLM256KTests.test_cd_outside_default_workspace_inspects_active_project_not_riftshell`:
the scripted response still describes RiftShell rather than the selected project.
It was included, not hidden or weakened, and remains routing work for Phase 4.
The skips are Phase 2 symlink tests requiring Windows symlink privileges.

The final focused acceptance run covers the new lifecycle suite, Phase 1 contracts,
the existing unified-loop tests and compaction tests:

```powershell
python -m pytest tests/test_execution_loop_reliability.py tests/test_agent_reliability_baseline.py tests/test_unified_loop_phase1.py tests/test_compaction_phase3.py -q --tb=short -p no:cacheprovider --basetemp .phase3_acceptance_tmp
```

Result: **44 passed, 3 xfailed** in 22.33 seconds. This includes the final helper
argument-binding and cancellation-message changes made after the broader run.
Ruff and diff whitespace checks passed for the changed modules (Git reported only
Windows line-ending notices). The broader suite includes existing local
process/loopback tests and offscreen UI callback checks; no live model provider,
interactive desktop session, packaged build or deployment was validated.

The working tree began clean at `0ed0d67`; existing Phase 1/2 reports remain
historical. Phase 3 changes the loop, one planner scope-change branch, the four
resolved baseline markers, and adds lifecycle tests plus this report. No automatic
GitHub push is part of this phase.
