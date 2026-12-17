"""Read-only database workload analysis from remote tracing systems."""

import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..analysis.scan import scan
from ..models import Lane, Mode, Record, Site
from .providers import Search, query
from .transport import Connection, reader
from .workload import SpanCount


class WorkloadGroup(SpanCount):
    site: Site | None
    match: Literal["site_id", "location", "unmatched"]
    mode: Mode
    lane: Lane
    errors: int
    timed: int
    elapsed_ns: int


class WorkloadReport(Record):
    provider: str
    service: str
    start: int
    end: int
    traces: int
    limit_reached: bool
    database_spans: int
    unmatched: int
    groups: tuple[WorkloadGroup, ...]
    diagnostics: tuple[str, ...]


@dataclass
class _Totals:
    calls: int = 0
    timed: int = 0
    elapsed_ns: int = 0
    errors: int = 0


class _Sites:
    def __init__(self, root):
        self.ids = {}
        self.lines = defaultdict(list)
        self.diagnostics = ()
        if root is not None:
            index = scan(root)
            self.diagnostics = index.diagnostics
            for site in index.sites:
                self.ids[site.id] = site
                self.lines[site.path, site.span[0]].append(site.id)

    def lookup(self, attrs):
        # Resolve only against the existing index. Remote paths never access the filesystem.
        key = attrs.get("segretrace.site_id")
        if key is not None:
            if isinstance(key, str) and key in self.ids:
                return key, "site_id"
            return "", "unmatched"
        path = attrs.get("code.file.path") or attrs.get("code.filepath")
        line = attrs.get("code.line.number") or attrs.get("code.lineno")
        if (
            isinstance(path, str)
            and len(path) <= 4096
            and str(line).isascii()
            and str(line).isdigit()
            and len(str(line)) <= 9
        ):
            parts = path.replace("\\", "/").split("/")
            if ".." not in parts and len(parts) <= 100:
                candidates = []
                for start in range(len(parts)):
                    candidates.extend(self.lines.get(("/".join(parts[start:]), int(line)), ()))
                if len(candidates) == 1:
                    return candidates[0], "location"
        return "", "unmatched"


def connect(
    config: Connection,
    *,
    root: str | Path | None = None,
    lookback: int = 900,
    end: int | None = None,
    limit: int = 50,
) -> WorkloadReport:
    """Query one provider directly and aggregate its database spans in memory."""
    end = int(time.time()) if end is None else end
    if not all(type(v) is int for v in (lookback, end, limit)):
        raise ValueError("Expected integer lookback, end and limit")
    if not 1 <= limit <= 500 or not 1 <= lookback <= 604800 or not lookback <= end <= 253402300799:
        raise ValueError("Use 1–500 traces, a 1–604800 second lookback and a valid Unix end time")
    window = Search(end - lookback, end, limit)
    totals = defaultdict(_Totals)
    count = unmatched = 0
    sites = _Sites(root)
    with reader(config) as get:
        for span in query(config, get, window):
            key, match = sites.lookup(span.attributes)
            mode = span.attributes.get("segretrace.mode")
            if mode not in ("sync", "async"):
                mode = "unknown"
            lane = span.attributes.get("segretrace.lane")
            if lane not in ("sync", "loop", "worker"):
                lane = "unknown"
            row = totals[key, match, span.backend, span.operation, mode, lane]
            count += 1
            unmatched += not key
            row.calls += 1
            row.errors += span.error
            if span.duration_ns is not None:
                row.elapsed_ns += span.duration_ns
                row.timed += 1
    groups = []
    for (key, match, backend, op, mode, lane), row in sorted(totals.items()):
        groups.append(
            WorkloadGroup(
                site=sites.ids.get(key),
                match=match,
                backend=backend,
                operation=op,
                mode=mode,
                lane=lane,
                calls=row.calls,
                timed=row.timed,
                elapsed_ns=row.elapsed_ns,
                errors=row.errors,
            )
        )
    groups.sort(key=lambda group: -group.elapsed_ns)
    return WorkloadReport(
        provider=config.provider,
        service=config.service,
        start=window.start,
        end=window.end,
        traces=window.traces,
        limit_reached=window.traces >= limit,
        database_spans=count,
        unmatched=unmatched,
        groups=tuple(groups),
        diagnostics=sites.diagnostics,
    )
