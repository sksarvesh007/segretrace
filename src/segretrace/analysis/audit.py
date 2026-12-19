"""Read-only runtime diagnostics, including observations the migration planner cannot edit."""

import math
from collections import OrderedDict
from pathlib import Path
from typing import Literal, get_args

from ..models import Record, Site, Summary
from ..tracing.capture import Capture
from ..tracing.storage import read_trace
from .scan import scan

IssueCategory = Literal[
    "sync_on_loop", "slow_execution", "execution_error", "incomplete", "repeated_read"
]
AUDIT_SIGNALS = (*get_args(IssueCategory), "unmatched", "dropped", "diagnostics", "empty")


class Issue(Record):
    category: IssueCategory
    site: Site | None
    occurrences: int
    max_duration_ns: int
    max_reads_per_scope: int | None = None


class Audit(Record):
    executions: int
    unmatched: int
    dropped: int
    slow_ms: float
    repeat_threshold: int = 5
    issues: tuple[Issue, ...]
    diagnostics: tuple[str, ...]

    @property
    def signals(self) -> frozenset[str]:
        """Return issue categories and evidence quality signals present in this audit."""
        found = {issue.category for issue in self.issues}
        for name in ("unmatched", "dropped", "diagnostics"):
            if getattr(self, name):
                found.add(name)
        if not self.executions:
            found.add("empty")
        return frozenset(found)


def audit(root, trace, *, slow_ms=100.0, repeat_threshold=5, max_groups=50_000) -> Audit:
    """Summarize independent signals per source site. A call can have multiple signals."""
    return _audit(root, trace, slow_ms, repeat_threshold, max_groups)


def _audit(root, trace, slow_ms, repeat_threshold, max_groups, *, on_repeated=None) -> Audit:
    if not math.isfinite(slow_ms) or slow_ms <= 0:
        raise ValueError("slow_ms must be finite and positive")
    if type(repeat_threshold) is not int or repeat_threshold < 2:
        raise ValueError("repeat_threshold must be an integer of at least 2")
    if type(max_groups) is not int or max_groups < 1:
        raise ValueError("max_groups must be a positive integer")
    inventory = scan(root)
    diagnostics = list(inventory.diagnostics)
    groups = OrderedDict()
    evicted = False
    peak = {}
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
            groups.clear()
            continue
        executions += 1
        site = sites.get(event.site_id)
        if site is None:
            unmatched += 1
        # A route label is shared by many requests. Only an explicit scope can
        # establish repeated calls within one request, even for interleaved tasks.
        if (
            site
            and event.scope_id
            and event.operation == "SELECT"
            and event.outcome == "ok"
            and not event.many
        ):
            group = (event.scope_id, site.id, event.adapter, event.backend, event.driver)
            reads, longest = groups.pop(group, (0, 0))
            reads += 1
            longest = max(longest, event.duration_ns)
            groups[group] = reads, longest
            if len(groups) > max_groups:
                groups.popitem(last=False)
                evicted = True
            if reads >= repeat_threshold:
                if reads == repeat_threshold and on_repeated is not None:
                    on_repeated(event)
                key = ("repeated_read", site.id)
                count, previous = totals.get(key, (0, 0))
                # Credit earlier reads once, at the first threshold crossing.
                count += reads if reads == repeat_threshold else 1
                totals[key] = count, max(previous, longest)
                peak[key] = max(peak.get(key, 0), reads)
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
    if evicted:
        diagnostics.append("Repeated-read tracking reached its group limit. Counts may be low.")
    return Audit(
        executions=executions,
        unmatched=unmatched,
        dropped=dropped,
        slow_ms=slow_ms,
        repeat_threshold=repeat_threshold,
        diagnostics=tuple(diagnostics),
        issues=tuple(
            Issue(
                category=category,
                site=sites.get(site_id),
                occurrences=count,
                max_duration_ns=longest,
                max_reads_per_scope=peak.get((category, site_id)),
            )
            for (category, site_id), (count, longest) in sorted(totals.items())
        ),
    )
