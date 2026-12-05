"""ai/runtime - Modular agent runtime components (memory, envelope, tool loop, fallbacks)."""
from __future__ import annotations

from ai.runtime.envelope import decode_json_value, extract_json_envelope, extract_json_tool_calls
from ai.runtime.local_fallbacks import LocalFallbackMixin
from ai.runtime.memory import MemoryManager, compact_memory_content
from ai.runtime.state_store import CheckpointRecord, RunRecord, RunStateStore, StepRecord
from ai.runtime.tool_loop import resolve_tool_calls_turn

__all__ = [
    "CheckpointRecord",
    "LocalFallbackMixin",
    "MemoryManager",
    "RunRecord",
    "RunStateStore",
    "StepRecord",
    "compact_memory_content",
    "decode_json_value",
    "extract_json_envelope",
    "extract_json_tool_calls",
    "resolve_tool_calls_turn",
]
