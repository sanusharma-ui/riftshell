"""ai/engine - Universal Claude-Code-grade coding engine primitives for RiftShell Orbit."""
from __future__ import annotations

from ai.engine.diff_review import review_working_changes
from ai.engine.model_profile import ModelProfile, resolve_model_profile
from ai.engine.project_brief import ProjectBrief, load_or_build_project_brief
from ai.engine.repo_index import FileIndex, RepoIndex, SymbolInfo
from ai.engine.rubrics import build_craftsmanship_rubric, detect_task_domains
from ai.engine.verifier import CheckOutcome, VerificationResult, find_related_tests, verify_changes

__all__ = [
    "CheckOutcome",
    "FileIndex",
    "ModelProfile",
    "ProjectBrief",
    "RepoIndex",
    "SymbolInfo",
    "VerificationResult",
    "build_craftsmanship_rubric",
    "detect_task_domains",
    "find_related_tests",
    "load_or_build_project_brief",
    "resolve_model_profile",
    "review_working_changes",
    "verify_changes",
]
