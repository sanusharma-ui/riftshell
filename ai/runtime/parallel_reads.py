"""Bounded independent inspections with isolated caches and ordered state merging."""
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from time import perf_counter

from ai.security.taint import TaintTracker
from ai.workspace_tools import ToolStepOutcome

PARALLEL_READ_TOOLS = frozenset({"read_file", "list_dir", "search_code", "glob_files"})


def execute_parallel_reads(executor, calls):
    """Caller must supply only independent inspection calls, never effects."""
    if any(call.name not in PARALLEL_READ_TOOLS for call in calls):
        raise ValueError("Parallel batch contains a non-inspection tool")

    def run(call):
        worker = copy(executor)
        worker._read_cache = dict(executor._read_cache)
        worker.taint = TaintTracker() if executor.taint is not None else None
        events = []
        worker.activity_callback = lambda kind, text: events.append((kind, text))
        started = perf_counter()
        if executor.cancelled and executor.cancelled():
            result = ToolStepOutcome("Not executed: task cancelled.", recoverable_error=True, error_code="cancelled")
        else:
            try:
                result = worker.execute_call(call)
            except Exception as exc:
                result = ToolStepOutcome(f"Inspection failed ({type(exc).__name__}).", recoverable_error=True, error_code="execution_error")
        return result, (perf_counter() - started) * 1000, worker, events

    with ThreadPoolExecutor(max_workers=min(4, len(calls))) as pool:
        results = list(pool.map(run, calls))
    ordered = []
    for result, elapsed, worker, events in results:
        executor._read_cache.update(worker._read_cache)
        if executor.taint is not None and worker.taint is not None:
            for event in worker.taint.events:
                executor.taint.mark(event.level, event.source, event.detail, event.markers)
        for kind, text in events:
            executor._emit(kind, text)
        ordered.append((result, elapsed))
    return ordered
