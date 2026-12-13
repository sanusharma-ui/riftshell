"""ai/runtime - Modular agent runtime components (memory, envelope, tool loop, fallbacks)."""
from __future__ import annotations

from ai.runtime.compaction import (
    compact_messages_to_budget,
    extract_working_memory,
    format_plan_checklist,
)
from ai.runtime.envelope import decode_json_value, extract_json_envelope, extract_json_tool_calls
from ai.runtime.local_fallbacks import LocalFallbackMixin
from ai.runtime.memory import MemoryManager, compact_memory_content
from ai.runtime.state_store import CheckpointRecord, RunRecord, RunStateStore, StepRecord
from ai.runtime.task_manager import (
    BackgroundTaskManager,
    cleanup_background_tasks,
    get_background_task_manager,
)
from ai.runtime.tool_loop import (
    SuspendedToolLoop,
    is_directory_change_command,
    resolve_tool_calls_turn,
    resume_suspended_tool_loop,
)

__all__ = [
    "BackgroundTaskManager",
    "CheckpointRecord",
    "LocalFallbackMixin",
    "MemoryManager",
    "RunRecord",
    "RunStateStore",
    "StepRecord",
    "SuspendedToolLoop",
    "cleanup_background_tasks",
    "compact_memory_content",
    "compact_messages_to_budget",
    "decode_json_value",
    "extract_json_envelope",
    "extract_json_tool_calls",
    "extract_working_memory",
    "format_plan_checklist",
    "get_background_task_manager",
    "is_directory_change_command",
    "resolve_tool_calls_turn",
    "resume_suspended_tool_loop",
]
