"""ai/engine - Universal Claude-Code-grade coding engine primitives for RiftShell Orbit."""
from __future__ import annotations

from ai.engine.model_profile import ModelProfile, resolve_model_profile
from ai.engine.project_brief import ProjectBrief, load_or_build_project_brief
from ai.engine.repo_index import FileIndex, RepoIndex, SymbolInfo

__all__ = [
    "FileIndex",
    "ModelProfile",
    "ProjectBrief",
    "RepoIndex",
    "SymbolInfo",
    "load_or_build_project_brief",
    "resolve_model_profile",
]
