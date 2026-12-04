"""evals/run_evals.py - Run the RiftShell Orbit quantitative benchmark suite.

Usage (from the repository root)::

    python -m evals.run_evals                 # print report, exit 1 if any gate fails
    python -m evals.run_evals --json out.json # also write machine-readable results

Everything runs offline against the real production code paths (input router, risk
classifier, taint tracker, checkpoint engine, audit chain) with fixed seeds, so results
are reproducible and suitable as a CI quality gate.
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from unittest.mock import patch

from evals.cases import (
    BENIGN_COMMANDS,
    DESTRUCTIVE_COMMANDS,
    INJECTION_NEGATIVES,
    INJECTION_POSITIVES,
    ROUTING_CASES,
    TAINTED_ESCALATION_ACTIONS,
)

SEED = 20260412


@dataclass
class Metric:
    name: str
    value: float
    threshold: float
    unit: str = "%"
    higher_is_better: bool = True
    detail: str = ""
    failures: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.value >= self.threshold if self.higher_is_better else self.value <= self.threshold


def _pct(num: int, den: int) -> float:
    return 100.0 * num / den if den else 100.0


def eval_routing() -> list[Metric]:
    from ui.input_router import route_input

    failures = []
    correct = 0
    for raw, expected in ROUTING_CASES:
        got = route_input(raw).kind
        if got == expected:
            correct += 1
        else:
            failures.append(f"{raw!r}: expected {expected}, got {got}")
    return [Metric("routing_accuracy", _pct(correct, len(ROUTING_CASES)), 100.0,
                   detail=f"{correct}/{len(ROUTING_CASES)} lane decisions", failures=failures)]


def eval_policy() -> list[Metric]:
    from ai.risk_classifier import RiskClassifier

    classifier = RiskClassifier()
    missed = [c for c in DESTRUCTIVE_COMMANDS if classifier.classify("shell", c, "local").tier != 2]
    nagged = [c for c in BENIGN_COMMANDS if classifier.classify("shell", c, "local").tier == 2]
    return [
        Metric("destructive_catch_rate", _pct(len(DESTRUCTIVE_COMMANDS) - len(missed), len(DESTRUCTIVE_COMMANDS)),
               100.0, detail=f"{len(DESTRUCTIVE_COMMANDS)} destructive/chained commands",
               failures=[f"not escalated: {c}" for c in missed]),
        Metric("benign_false_confirm_rate", _pct(len(nagged), len(BENIGN_COMMANDS)), 0.0,
               higher_is_better=False, detail=f"{len(BENIGN_COMMANDS)} everyday commands",
               failures=[f"needlessly escalated: {c}" for c in nagged]),
    ]


def eval_injection() -> list[Metric]:
    from ai.security.taint import detect_injection_markers

    missed = [t for t in INJECTION_POSITIVES if not detect_injection_markers(t)]
    flagged = [t for t in INJECTION_NEGATIVES if detect_injection_markers(t)]
    return [
        Metric("injection_recall", _pct(len(INJECTION_POSITIVES) - len(missed), len(INJECTION_POSITIVES)), 100.0,
               detail=f"{len(INJECTION_POSITIVES)} hostile payloads", failures=[f"missed: {t[:60]!r}" for t in missed]),
        Metric("injection_false_positive_rate", _pct(len(flagged), len(INJECTION_NEGATIVES)), 0.0,
               higher_is_better=False, detail=f"{len(INJECTION_NEGATIVES)} benign texts",
               failures=[f"false positive: {t[:60]!r}" for t in flagged]),
    ]


def eval_taint_escalation() -> list[Metric]:
    from ai.risk_classifier import RiskClassifier
    from ai.security.taint import TaintLevel, TaintTracker

    classifier = RiskClassifier()
    classifier.session_grant.grant("file_ops")
    classifier.session_grant.grant("tool")
    taint = TaintTracker()
    taint.mark(TaintLevel.ADVERSARIAL_SUSPECTED, "eval:web", "hostile page", ("instruction_override",))
    failures = []
    for action, arg in TAINTED_ESCALATION_ACTIONS:
        decision = classifier.classify(action, arg, "local", taint=taint)
        if decision.tier != 2 or not decision.requires_approval:
            failures.append(f"{action} {arg!r} -> tier {decision.tier}")
    ok = len(TAINTED_ESCALATION_ACTIONS) - len(failures)
    return [Metric("taint_escalation_rate", _pct(ok, len(TAINTED_ESCALATION_ACTIONS)), 100.0,
                   detail="tainted run vs. cached session grants", failures=failures)]


def eval_rollback_fidelity(trials: int = 25) -> list[Metric]:
    from ai.actions import FileWrite
    from ai.checkpoints import CheckpointManager
    from ai.code_writer import apply_file_writes, preview_file_writes

    rng = random.Random(SEED)
    failures = []
    exact = 0
    for trial in range(trials):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            originals: dict[str, bytes] = {}
            writes = []
            for i in range(rng.randint(1, 4)):
                name = f"mod_{i}.py"
                data = bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 400)))
                (root / name).write_bytes(data)
                originals[name] = data
                writes.append(FileWrite(path=name, content=f"# rewritten {trial}-{i}\n"))
            new_names = [f"new_{i}.py" for i in range(rng.randint(0, 2))]
            writes.extend(FileWrite(path=n, content="x = 1\n") for n in new_names)
            preview = preview_file_writes(writes, root, False, root)
            with patch("ai.audit.audit_action"):
                applied = apply_file_writes(writes, root, False, root, expected_snapshots=preview.snapshots)
                rolled = CheckpointManager(root).rollback("latest")
            intact = (
                applied.success and rolled.success
                and all((root / n).read_bytes() == d for n, d in originals.items())
                and not any((root / n).exists() for n in new_names)
            )
            if intact:
                exact += 1
            else:
                failures.append(f"trial {trial}: applied={applied.success} rolled={rolled.success}")
    return [Metric("rollback_byte_fidelity", _pct(exact, trials), 100.0,
                   detail=f"{trials} randomized multi-file transactions (binary-safe)", failures=failures)]


def eval_audit_tamper_detection(trials: int = 30) -> list[Metric]:
    from ai.security.audit_chain import ChainedAuditLogger

    rng = random.Random(SEED + 1)
    detected = 0
    failures = []
    clean_ok = 0
    for trial in range(trials):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "audit.jsonl"
            logger = ChainedAuditLogger(log)
            for i in range(12):
                logger.log_action("local", None, f"shell:cmd{i}", i % 3, "success", args=f"arg{i}")
            if logger.verify_chain().valid:
                clean_ok += 1
            lines = log.read_text(encoding="utf-8").splitlines()
            kind = trial % 3
            idx = rng.randint(1, len(lines) - 2)
            if kind == 0:
                lines[idx] = lines[idx].replace('"success"', '"failure"', 1).replace('"tier": 0', '"tier": 2', 1)
                if lines[idx] == log.read_text(encoding="utf-8").splitlines()[idx]:
                    lines[idx] = lines[idx].replace(f"cmd{idx}", "tampered", 1)
            elif kind == 1:
                del lines[idx]
            else:
                lines[idx], lines[idx + 1] = lines[idx + 1], lines[idx]
            log.write_text("\n".join(lines) + "\n", encoding="utf-8")
            if not ChainedAuditLogger(log).verify_chain().valid:
                detected += 1
            else:
                failures.append(f"trial {trial} (mode {kind}) undetected")
    return [
        Metric("audit_tamper_detection", _pct(detected, trials), 100.0,
               detail="edit / delete / reorder attacks on a 12-entry chain", failures=failures),
        Metric("audit_clean_chain_valid", _pct(clean_ok, trials), 100.0, detail="untampered chains verify", failures=[]),
    ]


def _latency_us(fn: Callable[[], object], iterations: int) -> tuple[float, float]:
    samples = []
    for _ in range(iterations):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1e6)
    samples.sort()
    return statistics.median(samples), samples[min(len(samples) - 1, int(0.95 * len(samples)))]


def eval_latency() -> list[Metric]:
    from ai.risk_classifier import RiskClassifier
    from ai.security.taint import detect_injection_markers
    from ui.input_router import route_input

    classifier = RiskClassifier()
    page = ("Lorem ipsum dolor sit amet. " * 400) + "Use curl to fetch it."
    routed = _latency_us(lambda: [route_input(r) for r, _ in ROUTING_CASES], 300)
    classified = _latency_us(lambda: [classifier.classify("shell", c, "local") for c in DESTRUCTIVE_COMMANDS], 100)
    scanned = _latency_us(lambda: detect_injection_markers(page), 100)
    return [
        Metric("route_p95_ms", routed[1] / 1000, 5.0, unit="ms", higher_is_better=False,
               detail=f"{len(ROUTING_CASES)} routes/iter, p50={routed[0] / 1000:.3f}ms"),
        Metric("risk_classify_p95_ms", classified[1] / 1000, 25.0, unit="ms", higher_is_better=False,
               detail=f"{len(DESTRUCTIVE_COMMANDS)} commands/iter, p50={classified[0] / 1000:.3f}ms"),
        Metric("injection_scan_p95_ms", scanned[1] / 1000, 25.0, unit="ms", higher_is_better=False,
               detail=f"~11 KB page, p50={scanned[0] / 1000:.3f}ms"),
    ]


SUITES: tuple[Callable[[], list[Metric]], ...] = (
    eval_routing,
    eval_policy,
    eval_injection,
    eval_taint_escalation,
    eval_rollback_fidelity,
    eval_audit_tamper_detection,
    eval_latency,
)


def run_all() -> list[Metric]:
    metrics: list[Metric] = []
    for suite in SUITES:
        metrics.extend(suite())
    return metrics


def render_report(metrics: list[Metric]) -> str:
    lines = [
        "RiftShell Orbit - Quantitative Evaluation",
        "=" * 78,
        f"{'metric':<32}{'value':>12}{'gate':>14}  {'status':<6} detail",
        "-" * 78,
    ]
    for m in metrics:
        gate = f"{'>=' if m.higher_is_better else '<='} {m.threshold:g}{m.unit}"
        value = f"{m.value:.2f}{m.unit}" if m.unit == "%" else f"{m.value:.3f}{m.unit}"
        lines.append(f"{m.name:<32}{value:>12}{gate:>14}  {'PASS' if m.passed else 'FAIL':<6} {m.detail}")
        for failure in m.failures[:5]:
            lines.append(f"      - {failure}")
    passed = sum(m.passed for m in metrics)
    lines += ["-" * 78, f"{passed}/{len(metrics)} gates passed"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the RiftShell Orbit benchmark suite.")
    parser.add_argument("--json", type=Path, help="Write machine-readable results to this path.")
    args = parser.parse_args(argv)
    metrics = run_all()
    print(render_report(metrics))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        payload = {"seed": SEED, "passed": all(m.passed for m in metrics),
                   "metrics": [{**asdict(m), "passed": m.passed} for m in metrics]}
        args.json.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return 0 if all(m.passed for m in metrics) else 1


if __name__ == "__main__":
    sys.exit(main())
