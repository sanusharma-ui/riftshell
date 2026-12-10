# Phase 2: workspace tool contracts

Completed 2026-12-10. Scope: built-in tool inputs, recoverable errors, accurate file
read results, and shell/diagnostic status. This is not completion of the six-phase
agent reliability project.

## Changes

- `ai/tool_contracts.py` validates the JSON Schema subset used by built-in tools.
  It rejects missing required fields, wrong types (including string booleans and
  boolean integers), unknown fields, blank identifiers, NUL characters, invalid
  enums, invalid ranges, non-finite numbers, and invalid nested checklist items.
  It does not coerce malformed model arguments into executable values.
- `ai/workspace_tools.py` publishes bounds in tool schemas and validates the same
  schemas before dispatch. A missing `write_file.content` cannot silently stage an
  empty replacement; explicitly empty content remains valid and requires review.
  Invalid arguments return correction guidance without executing the handler.
- `ToolStepOutcome` retains its existing observation/action/error fields and adds
  `status` (`success`, `error`, `proposed`), `error_code`, and structured `data`.
  Proposed writes report `applied: false`; safe shell results carry real exit codes.
  Built-in shell callbacks returning only boolean success report an unknown exit
  code (`None`), rather than inventing one. Existing text consumers remain usable.
- Expected filesystem/argument exceptions return errors to the tool loop. Encoding
  errors and directory write targets have explicit error categories. Runtime errors
  do not claim that no effect occurred or invite blind retries.
- File reads report the actual returned line range, truncation, and next unread
  line. Incomplete reads are not cached as complete. Oversized individual lines are
  explicitly labeled partial; out-of-range reads return an error. Reads/edits reject
  invalid UTF-8 instead of silently replacing bytes. Unreadable originals are not
  recorded as empty backups during staging.
- `ai/engine/diagnostics.py` exposes structured `DiagnosticResult` while retaining
  `run_diagnostic_check()` as the text interface for existing engine callers.
  Diagnostic success now follows the actual exit code, not words in stdout.
  Missing tools, missing targets, no tests collected, timeouts, and Git failures
  are errors. A successful result containing `FAILED` in a filename stays successful.
- Diagnostic targets are resolved before fuzzy file lookup. `../same.py` is not
  reinterpreted as an inside-workspace file. Search and glob filter resolved file
  links outside the workspace and links to protected filenames.

All file changes still go through the existing review/application flow. No new
shell allowlist, privilege grant, automatic installation, mode switch, or automatic
effect retry was introduced.

## Regression contracts

`tests/test_tool_contracts.py` covers malformed inputs before dispatch, unchanged
files and plan state after rejection, explicit empty files, whitespace-preserving
edits, incomplete read pagination/cache behavior, encoding protection, diagnostic
status and target checks, schema publication, and recovery from invalid arguments
within the actual tool loop using a scripted model.

AR-05 in `tests/test_agent_reliability_baseline.py` is now a normal passing test.
Its expected-failure marker was removed. AR-01/02/03/04/06/07/08 remain unresolved
and strict expected failures for later phases. The Phase 1 report is a historical
baseline; its original counts have not been rewritten.

## Verification

Final focused run:

```powershell
python -m pytest tests/test_tool_contracts.py tests/test_agent_reliability_baseline.py -q -rs --tb=short -p no:cacheprovider --basetemp .phase2_final_tmp
```

**65 passed, 2 skipped, 7 xfailed** (3.56 seconds). Skips are the two real file
symlink tests: this Windows account cannot create file symlinks. The link-filter
code is implemented but those integration checks are not verified on this machine.

Broader regression run:

```powershell
python -m pytest tests/test_tool_contracts.py tests/test_agent_reliability_baseline.py tests/test_toolkit_phase2.py tests/test_compaction_phase3.py tests/test_unified_loop_phase1.py tests/test_safety.py tests/test_security_engine.py tests/test_workspace_agent.py tests/test_state_and_checkpoints.py tests/test_mcp_client.py tests/test_native_tool_calling.py tests/test_engine_phase1.py tests/test_engine_phase2.py tests/test_engine_p2_final.py tests/test_engine_p0_p1.py -q --tb=short -p no:cacheprovider --basetemp .phase2_regression_tmp --deselect tests/test_native_tool_calling.py::ActiveDirectoryAndLocalLLM256KTests::test_cd_outside_default_workspace_inspects_active_project_not_riftshell
```

**159 passed, 2 skipped, 1 deselected, 7 xfailed, 49 subtests passed** (63.22
seconds). The deselected active-directory test was already failing in Phase 1 and
belongs to routing/provider work. The known failing query-routing suite was not
included. The broader run preceded the final specialization of encoding/directory
exception messages; the final focused run above includes those changes.

Ruff passed for the changed production/test modules; `git diff --check` passed
with Windows line-ending notices only. No GUI or live provider validation was run.
No new dependencies are needed. Pre-existing user edits to planner, prompts,
providers, and mode tests were preserved.

## Remaining scope

- Native/JSON adapters can still normalize malformed provider arguments before
  they reach the executor. Provider transport parity remains Phase 5 work.
- External MCP arguments are checked for object shape; full third-party schemas
  remain server-owned. The built-in schema validator is deliberately not a complete
  JSON Schema implementation.
- The execution loop still consumes textual observations; the additive structured
  metadata is available for subsequent loop/state improvements.
- Phase 3 must address lost batches, approval/resume continuity, all staged-write
  validation exits, and verification continuation. The seven known expected
  failures must not be interpreted as fixed or production-ready behavior.
