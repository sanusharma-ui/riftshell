# Autonomous coding workflow audit

Date: 2026-12-12

## Existing architecture

- `ai/llm.py` routes natural-language requests, selects providers, and coordinates
  the native/JSON tool loop. Existing tests cover English and Hinglish requests,
  including unfamiliar requests and changing the active workspace.
- `ai/runtime/tool_loop.py` explores, stages edits, observes results, repairs syntax
  errors, and suspends/resumes across approval. Round limits, duplicate guards,
  context compaction, and cancellation between calls were already implemented.
- `ai/workspace_tools.py` provides directory, glob, text and symbol search, bounded
  reads, plans, diagnostics, surgical replacement, and staged file creation.
  `ai/engine/repo_index.py` supplies the code map and symbol index.
- `ai/project_agent.py` supplies the alternative explore/roadmap/implement flow,
  SEARCH/REPLACE and unified-diff parsing, and targeted post-write verification.
- `ai/code_writer.py` already provides reviewed diffs, stale-file protection,
  atomic transactions, backups, and rollback. The safety/risk modules gate effects.
- `ui/orbit/workers.py` executes planning and writes off the Qt UI thread;
  `ui/orbit/panel.py` owns approval, progress, cancellation and input state.

The baseline suite passed 572 tests, skipped 3, and tracked 2 expected failures
(completion persistence and Gemini history); 1,449 subtests passed.

## Gaps addressed

### Recovery and completion

Added a task-wide recovery budget to the unified loop. Failures and unresolved
checks survive approval suspension and prompt compaction. Successful discovery
calls do not reset the budget. Syntax repair uses the same limit; a rejected or
cancelled action still stops without replanning. Unknown executor outcomes still
stop for inspection rather than automatically repeating possible side effects.

`OrbitMode.max_retries` defaults to 3 and accepts integers from 0 to 20. It is
editable in Orbit Execution Modes and supported in `AI_MODES_FILE`. Older mode
JSON remains compatible. Zero disables automatic repair after a failure. The
initial failure plus at most `max_retries` failed repair attempts exhausts the
task budget; the existing planning/action limits apply independently.

The roadmap agent uses the selected retry setting for its per-step verification
repair limit; its existing explicit constructor override remains available.

Actions now carry runtime-owned outcomes. A model cannot set execution success
through its JSON payload. Unresolved tool failures, unfinished plan steps and
applied code lacking a subsequent recognized check produce an incomplete result.
Successful test/lint observations are evidence that checks ran, not proof of
complete test coverage or semantic correctness. Documentation-only edits do not
require a code check. An unresolved failed check must itself be resolved; passing
an unrelated check does not erase it.

The desktop and persistent run state distinguish incomplete, stopped, limited,
and completed work. Stopping between successful steps no longer records completion.
The legacy loop no longer says "Done" when its last command failed.

### Responsive command execution

`ai/runtime/process.py` runs argv-based diagnostic subprocesses with:

- independent, bounded stdout/stderr tails and real exit codes;
- bounded pipe queues and throttled output events through the existing activity UI;
- timeout and cooperative cancellation, including cancellation before launch;
- Windows Job containment, a process-tree fallback, and POSIX process groups;
- hidden Windows subprocess windows and closed stdin.

Diagnostics and the roadmap verifier share this runner. Cancellation/activity
callbacks are scoped to the worker thread and reset after each tool invocation.
Provider network requests retain their existing SDK timeout behavior; this change
does not make an in-flight provider HTTP call instantly interruptible.

### Provider continuity and surgical edits

Gemini now receives canonical call/result history on both Interactions and
GenerateContent paths. Opaque signed replay records remain attached to their
calls across approval and compaction; they are not shown in activity summaries.
Interactions requests continue using `store=False`.

The wire format follows Google's [stateless function-calling documentation](https://ai.google.dev/gemini-api/docs/get-started).
Tests exercise the format with scripted providers; the active test interpreter
does not have `google-genai`, so this is not a live SDK/provider compatibility claim.

Surgical edits now retain uniform CRLF line endings from the original file. Existing
LF fixture tests explicitly write LF bytes on Windows; a real repair workflow
asserts CRLF preservation on disk. Full-file writes remain reviewed, and tool
guidance prefers surgical edits after reading existing source.

## Verification

`tests/test_autonomous_workflows.py` covers a real local failing pytest invocation,
targeted repair, an unapplied review proposal, transactional application, and a
passing rerun with exit codes in model history. It also covers repair limits across
approvals, unverified/incomplete outcomes, configuration compatibility, output
streaming, bounded logs, timeouts, cancellation, descendant cleanup and signed
Gemini replay. The two original expected failures are now ordinary passing tests.

Final regression command:

```powershell
$env:QT_QPA_PLATFORM='offscreen'
python -m pytest -q -p no:cacheprovider --basetemp .pytest_autonomy_verified
```

Result: **592 passed, 3 skipped, 1,449 subtests passed**, with no expected failures,
in 65.95 seconds. Compilation (`python -m compileall -q ai ui
tests/test_autonomous_workflows.py`) and `git diff --check` also passed.
Ruff is unavailable in the active interpreter; no dependency
installation or EXE build is included. Live cloud/local model quality, interactive
desktop behavior, packaged launch and clean-machine installation still require
separate validation.
