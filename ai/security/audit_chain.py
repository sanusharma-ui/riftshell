"""ai/security/audit_chain.py - Tamper-evident SHA-256 hash-chained audit logger.

Every appended JSONL record commits to the cryptographic SHA-256 digest of the
immediately preceding record (`prev_hash` -> `entry_hash`), forming an append-only
hash chain that detects tampering, line deletion, or reordering via `verify_chain()`.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock

GENESIS_HASH = "0" * 64
LEGACY_BRIDGE_HASH = "LEGACY_UNHASHED_PREDECESSOR"

_KV_SECRET_RE = re.compile(
    r"(?i)(password|passwd|pwd|pass|token|api[_-]?key|secret|otp|totp|cvv|cvc|credit|card)"
    r"(\s*[:=]\s*)\S+"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_PROVIDER_KEY_RE = re.compile(
    r"\b(?:gsk_[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_-]{20,}|sk-[A-Za-z0-9_-]{16,}|\d{8,10}:[A-Za-z0-9_-]{30,})\b"
)
_CARD_NUMBER_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")


def canonical_record_hash(payload: dict) -> str:
    """Compute deterministic SHA-256 over a record excluding `entry_hash`."""
    body = {k: v for k, v in payload.items() if k != "entry_hash"}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class AuditVerificationReport:
    """Result of verifying the cryptographic audit log chain."""

    valid: bool
    total_entries: int
    chained_entries: int
    legacy_entries: int
    head_hash: str
    error_line: int | None = None
    error_reason: str = ""


class ChainedAuditLogger:
    """Thread-safe, secret-redacting, SHA-256 hash-chained audit logger."""

    def __init__(self, log_path: Path | str | None = None) -> None:
        self._lock = RLock()
        if log_path is None:
            self.log_path = Path.home() / ".riftshell" / "audit.jsonl"
        else:
            self.log_path = Path(log_path)
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    @classmethod
    def redact_secrets(cls, text: str) -> str:
        """Redact credentials, API keys, Bearer tokens, OTPs, and card numbers."""
        if not text:
            return ""
        cleaned = str(text)
        cleaned = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", cleaned)
        cleaned = _BEARER_RE.sub(r"\1[REDACTED]", cleaned)
        cleaned = _PROVIDER_KEY_RE.sub("[REDACTED_KEY]", cleaned)
        cleaned = _CARD_NUMBER_RE.sub("[REDACTED_CARD]", cleaned)
        return cleaned[:1000]

    def _read_tail_state(self) -> tuple[int, str]:
        """Return `(next_seq, prev_hash)` based on the current log tail."""
        try:
            if not self.log_path.is_file():
                return 1, GENESIS_HASH
            lines = [
                line.strip()
                for line in self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip()
            ]
        except OSError:
            return 1, GENESIS_HASH

        if not lines:
            return 1, GENESIS_HASH

        try:
            last = json.loads(lines[-1])
        except json.JSONDecodeError:
            return len(lines) + 1, LEGACY_BRIDGE_HASH

        if isinstance(last, dict) and isinstance(last.get("entry_hash"), str) and len(last["entry_hash"]) == 64:
            seq = int(last.get("seq", len(lines))) + 1
            return seq, last["entry_hash"]
        return len(lines) + 1, LEGACY_BRIDGE_HASH

    def log_action(
        self,
        source: str,
        user_id: int | None,
        action: str,
        tier: int,
        result: str,
        success: bool = True,
        args: str = "",
        tainted: bool = False,
    ) -> str:
        """Append a cryptographically chained entry and return its `entry_hash`."""
        with self._lock:
            seq, prev_hash = self._read_tail_state()
            record: dict[str, object] = {
                "seq": seq,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "source": str(source or "local"),
                "user_id": user_id,
                "action": self.redact_secrets(action),
                "args": self.redact_secrets(args),
                "tier": int(tier),
                "tainted": bool(tainted),
                "result": self.redact_secrets(result),
                "success": bool(success),
                "prev_hash": prev_hash,
            }
            digest = canonical_record_hash(record)
            record["entry_hash"] = digest
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8") as stream:
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError:
                pass
            return digest

    def verify_chain(self) -> AuditVerificationReport:
        """Verify cryptographic integrity across the entire audit JSONL file."""
        with self._lock:
            try:
                if not self.log_path.is_file():
                    return AuditVerificationReport(
                        valid=True,
                        total_entries=0,
                        chained_entries=0,
                        legacy_entries=0,
                        head_hash=GENESIS_HASH,
                    )
                raw_lines = [
                    line.strip()
                    for line in self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if line.strip()
                ]
            except OSError as exc:
                return AuditVerificationReport(
                    valid=False,
                    total_entries=0,
                    chained_entries=0,
                    legacy_entries=0,
                    head_hash="",
                    error_line=0,
                    error_reason=f"Cannot read audit log: {exc}",
                )

            if not raw_lines:
                return AuditVerificationReport(
                    valid=True,
                    total_entries=0,
                    chained_entries=0,
                    legacy_entries=0,
                    head_hash=GENESIS_HASH,
                )

            expected_prev = GENESIS_HASH
            expected_seq: int | None = None
            chained_count = 0
            legacy_count = 0
            last_hash = GENESIS_HASH

            for line_no, raw in enumerate(raw_lines, start=1):
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    return AuditVerificationReport(
                        valid=False,
                        total_entries=len(raw_lines),
                        chained_entries=chained_count,
                        legacy_entries=legacy_count,
                        head_hash=last_hash,
                        error_line=line_no,
                        error_reason="Corrupted JSON entry",
                    )

                if not isinstance(entry, dict):
                    return AuditVerificationReport(
                        valid=False,
                        total_entries=len(raw_lines),
                        chained_entries=chained_count,
                        legacy_entries=legacy_count,
                        head_hash=last_hash,
                        error_line=line_no,
                        error_reason="Audit record is not a JSON object",
                    )

                # Legacy pre-chain entries are allowed ONLY before chained entries begin
                if "entry_hash" not in entry:
                    if chained_count > 0:
                        return AuditVerificationReport(
                            valid=False,
                            total_entries=len(raw_lines),
                            chained_entries=chained_count,
                            legacy_entries=legacy_count,
                            head_hash=last_hash,
                            error_line=line_no,
                            error_reason="Unsigned entry injected after chained entries started",
                        )
                    legacy_count += 1
                    expected_prev = LEGACY_BRIDGE_HASH
                    continue

                recorded_prev = entry.get("prev_hash")
                if recorded_prev != expected_prev:
                    return AuditVerificationReport(
                        valid=False,
                        total_entries=len(raw_lines),
                        chained_entries=chained_count,
                        legacy_entries=legacy_count,
                        head_hash=last_hash,
                        error_line=line_no,
                        error_reason=f"Broken prev_hash link (expected {expected_prev[:12]}..., got {str(recorded_prev)[:12]}...)",
                    )

                seq = entry.get("seq")
                if not isinstance(seq, int):
                    return AuditVerificationReport(
                        valid=False,
                        total_entries=len(raw_lines),
                        chained_entries=chained_count,
                        legacy_entries=legacy_count,
                        head_hash=last_hash,
                        error_line=line_no,
                        error_reason="Missing or non-integer sequence number",
                    )
                if expected_seq is not None and seq != expected_seq:
                    return AuditVerificationReport(
                        valid=False,
                        total_entries=len(raw_lines),
                        chained_entries=chained_count,
                        legacy_entries=legacy_count,
                        head_hash=last_hash,
                        error_line=line_no,
                        error_reason=f"Sequence gap or reordering detected (expected seq={expected_seq}, got seq={seq})",
                    )

                computed = canonical_record_hash(entry)
                if entry.get("entry_hash") != computed:
                    return AuditVerificationReport(
                        valid=False,
                        total_entries=len(raw_lines),
                        chained_entries=chained_count,
                        legacy_entries=legacy_count,
                        head_hash=last_hash,
                        error_line=line_no,
                        error_reason="Entry SHA-256 signature mismatch (record content was modified)",
                    )

                chained_count += 1
                last_hash = computed
                expected_prev = computed
                expected_seq = seq + 1

            return AuditVerificationReport(
                valid=True,
                total_entries=len(raw_lines),
                chained_entries=chained_count,
                legacy_entries=legacy_count,
                head_hash=last_hash,
            )
