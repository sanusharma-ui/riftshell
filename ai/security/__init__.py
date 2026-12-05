"""ai/security - Unified AST Policy Engine, Information-Flow Taint Tracking & Hash-Chained Audit."""
from __future__ import annotations

from ai.security.ast_policy import (
    action_has_external_or_mutating_effect,
    format_taint_escalation_reason,
    has_shell_subexpression_or_metachar,
    is_dedicated_temp_path,
    split_shell_statements,
)
from ai.security.audit_chain import (
    GENESIS_HASH,
    AuditVerificationReport,
    ChainedAuditLogger,
    canonical_record_hash,
)
from ai.security.taint import (
    TaintEvent,
    TaintLevel,
    TaintTracker,
    detect_injection_markers,
)

__all__ = [
    "AuditVerificationReport",
    "ChainedAuditLogger",
    "GENESIS_HASH",
    "TaintEvent",
    "TaintLevel",
    "TaintTracker",
    "action_has_external_or_mutating_effect",
    "canonical_record_hash",
    "detect_injection_markers",
    "format_taint_escalation_reason",
    "has_shell_subexpression_or_metachar",
    "is_dedicated_temp_path",
    "split_shell_statements",
]
