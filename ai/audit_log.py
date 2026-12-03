"""Audit logging for Orbit actions with secret redaction and SHA-256 hash chaining."""

from __future__ import annotations

from pathlib import Path

from ai.security.audit_chain import (
    GENESIS_HASH,
    AuditVerificationReport,
    ChainedAuditLogger,
    canonical_record_hash,
)

AuditLogger = ChainedAuditLogger

_global_logger: ChainedAuditLogger | None = None


def get_audit_logger(log_path: Path | str | None = None) -> ChainedAuditLogger:
    global _global_logger
    if log_path is not None:
        return ChainedAuditLogger(log_path=log_path)
    if _global_logger is None:
        _global_logger = ChainedAuditLogger()
    return _global_logger


def audit_action(
    source: str,
    user_id: int | None,
    action: str,
    tier: int,
    result: str,
    success: bool = True,
    args: str = "",
    tainted: bool = False,
) -> str:
    """Append a secret-redacted, SHA-256 hash-chained audit record."""
    return get_audit_logger().log_action(
        source,
        user_id,
        action,
        tier,
        result,
        success=success,
        args=args,
        tainted=tainted,
    )


def verify_audit_chain(log_path: Path | str | None = None) -> AuditVerificationReport:
    """Verify cryptographic hash-chain integrity of the audit log."""
    return get_audit_logger(log_path=log_path).verify_chain()


__all__ = [
    "AuditLogger",
    "AuditVerificationReport",
    "ChainedAuditLogger",
    "GENESIS_HASH",
    "audit_action",
    "canonical_record_hash",
    "get_audit_logger",
    "verify_audit_chain",
]
