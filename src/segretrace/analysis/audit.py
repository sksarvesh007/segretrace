"""Read-only runtime diagnostics, including observations the migration planner cannot edit."""

import math
from pathlib import Path
from typing import Literal

from ..models import Record, Site, Summary
from ..tracing.capture import Capture
from ..tracing.storage import read_trace
from .scan import scan


class Issue(Record):
    category: Literal["sync_on_loop", "slow_execution", "execution_error", "incomplete"]
    site: Site | None
    occurrences: int
    max_duration_ns: int


class Audit(Record):
    executions: int
    unmatched: int
    dropped: int
    slow_ms: float
    issues: tuple[Issue, ...]
    diagnostics: tuple[str, ...]


def audit(root, trace, *, slow_ms=100.0) -> Audit:
    """Summarize independent signals per source site. A call can have multiple signals."""
    if not math.isfinite(slow_ms) or slow_ms <= 0:
        raise ValueError("slow_ms must be finite and positive")
    inventory = scan(root)
    sites = {site.id: site for site in inventory.sites}
    totals = {}
    executions = dropped = unmatched = 0
    if isinstance(trace, Capture):
        if trace.writer:
            trace = trace.writer.path
        else:
            dropped = trace.dropped
            trace = trace.events
    if isinstance(trace, (str, Path)):
        trace = read_trace(trace)
    threshold = slow_ms * 1_000_000
    for event in trace:
        if isinstance(event, Summary):
            dropped += event.dropped
            continue
        executions += 1
        site = sites.get(event.site_id)
        if site is None:
            unmatched += 1
        categories = []
        if event.mode == "sync" and event.lane == "loop":
            categories.append("sync_on_loop")
        if event.duration_ns >= threshold:
            categories.append("slow_execution")
        if event.outcome == "error":
            categories.append("execution_error")
        elif event.outcome == "incomplete":
            categories.append("incomplete")
        for category in categories:
            key = category, site.id if site else ""
            count, longest = totals.get(key, (0, 0))
            totals[key] = count + 1, max(longest, event.duration_ns)
    return Audit(
        executions=executions,
        unmatched=unmatched,
        dropped=dropped,
        slow_ms=slow_ms,
        diagnostics=inventory.diagnostics,
        issues=tuple(
            Issue(
                category=category,
                site=sites.get(site_id),
                occurrences=count,
                max_duration_ns=longest,
            )
            for (category, site_id), (count, longest) in sorted(totals.items())
        ),
    )
