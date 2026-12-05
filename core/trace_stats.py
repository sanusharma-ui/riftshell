"""core/trace_stats.py - Latency statistics over Orbit runtime telemetry spans."""
from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any


def percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile (``pct`` in 0-100) over a non-empty list."""
    if not values:
        raise ValueError("percentile() requires at least one value")
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


@dataclass(frozen=True)
class StageStats:
    stage: str
    count: int
    p50_ms: float
    p95_ms: float
    max_ms: float
    total_ms: float


def summarize_spans(events: Iterable[Mapping[str, Any]]) -> list[StageStats]:
    """Group spans by ``stage`` and compute latency stats; spans without timing are ignored."""
    buckets: dict[str, list[float]] = defaultdict(list)
    for ev in events:
        elapsed = ev.get("elapsed_seconds")
        if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)) or elapsed < 0:
            continue
        buckets[str(ev.get("stage", ev.get("event", "span")))].append(float(elapsed) * 1000.0)
    stats = [
        StageStats(
            stage=stage,
            count=len(vals),
            p50_ms=percentile(vals, 50),
            p95_ms=percentile(vals, 95),
            max_ms=max(vals),
            total_ms=sum(vals),
        )
        for stage, vals in buckets.items()
    ]
    return sorted(stats, key=lambda s: s.total_ms, reverse=True)
