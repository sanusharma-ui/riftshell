"""ai/engine - Universal Claude-Code-grade coding engine primitives for RiftShell Orbit."""
from __future__ import annotations

from ai.engine.diagnostics import (
    ALLOWED_DIAGNOSTIC_CHECKS,
    run_diagnostic_check,
    run_safe_workspace_command,
)
from ai.engine.diff_review import review_working_changes
from ai.engine.git_context import capture_git_context
from ai.engine.hybrid_router import is_hybrid_env_enabled, select_phase_providers
from ai.engine.model_profile import ModelProfile, resolve_model_profile
from ai.engine.project_brief import ProjectBrief, load_or_build_project_brief
from ai.engine.repo_index import FileIndex, RepoIndex, SymbolInfo
from ai.engine.rubrics import build_craftsmanship_rubric, detect_task_domains
from ai.engine.verifier import CheckOutcome, VerificationResult, find_related_tests, verify_changes

__all__ = [
    "ALLOWED_DIAGNOSTIC_CHECKS",
    "CheckOutcome",
    "FileIndex",
    "ModelProfile",
    "ProjectBrief",
    "RepoIndex",
    "SymbolInfo",
    "VerificationResult",
    "build_craftsmanship_rubric",
    "capture_git_context",
    "detect_task_domains",
    "find_related_tests",
    "is_hybrid_env_enabled",
    "load_or_build_project_brief",
    "resolve_model_profile",
    "review_working_changes",
    "run_diagnostic_check",
    "run_safe_workspace_command",
    "select_phase_providers",
    "verify_changes",
]
