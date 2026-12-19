"""Bounded, in-process comparisons of deterministic application paths."""

import asyncio
import hashlib
import json
import math
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import perf_counter_ns

from sqlalchemy import event
from sqlalchemy.orm import Session

from .analysis.audit import _audit
from .analysis.plan import plan
from .models import Execution, Lane, Mode, Record, Site
from .tracing.capture import capture, origin
from .tracing.storage import read_trace


@dataclass(frozen=True)
class Scenario:
    """A local, repeatable async operation returning a canonical JSON-compatible result."""

    run: Callable[[], Awaitable[object]]
    max_sql: int | None = None
    max_orm_loads: int | None = None

    def __post_init__(self):
        if not callable(self.run):
            raise TypeError("Provide an async callable")
        for limit in (self.max_sql, self.max_orm_loads):
            if limit is not None and (type(limit) is not int or limit < 0):
                raise ValueError("Scenario limits must be nonnegative integers")


class Observation(Record):
    site: Site | None
    mode: Mode
    lane: Lane
    operation: str
    calls: int
    total_ns: int
    max_ns: int
    migration: str


class PathResult(Record):
    label: str
    requests: int
    control_p95_ms: float
    traced_p95_ms: float
    sql: int
    peak_sql: int
    sql_limit: int | None
    orm_loads: int
    peak_orm_loads: int
    orm_limit: int | None
    sync_on_loop: int
    observations: tuple[Observation, ...]
    suggestions: tuple[str, ...]


class StressReport(Record):
    requests_per_batch: int
    concurrency: int
    paths: tuple[PathResult, ...]
    recorded: int
    unmatched: int
    dropped: int
    unattributed: int
    signals: dict[str, int]
    diagnostics: tuple[str, ...]
    eligible_edits: int
    passed: bool


@dataclass
class _Request:
    label: str
    sql: int = 0
    loads: int = 0


@dataclass
class _Samples:
    repeated: bool = False
    control: list[int] = field(default_factory=list)
    traced: list[int] = field(default_factory=list)
    requests: list[_Request] = field(default_factory=list)
    calls: dict = field(default_factory=dict)

    def add(self, item: Execution, site: Site | None):
        key = (site.id if site else None, item.mode, item.lane, item.operation)
        count, total, peak = self.calls.get(key, (0, 0, 0))
        self.calls[key] = count + 1, total + item.duration_ns, max(peak, item.duration_ns)


_active = ContextVar("_segretrace_stress", default=None)
_guard = Lock()


def _loaded(session, instance):
    current = _active.get()
    if current is not None:
        current.loads += 1


def _digest(value):
    # No response bytes, bind values, ORM objects or identifiers in the report.
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).digest()


def _p95(samples):
    return round(sorted(samples)[math.ceil(len(samples) * 0.95) - 1] / 1_000_000, 6)


def _result(label, case, samples, findings):
    observations = []
    for (site_id, mode, lane, operation), (calls, total, peak) in samples.calls.items():
        finding = findings.get(site_id)
        observations.append(
            Observation(
                site=finding.site if finding else None,
                mode=mode,
                lane=lane,
                operation=operation,
                calls=calls,
                total_ns=total,
                max_ns=peak,
                migration=finding.reason if finding else "unmatched",
            )
        )
    observations.sort(
        key=lambda o: (
            -(o.total_ns if o.mode == "sync" and o.lane == "loop" else 0),
            -o.total_ns,
            o.site.id if o.site else "",
            o.mode,
            o.lane,
            o.operation,
        )
    )
    blocking = sum(o.calls for o in observations if o.mode == "sync" and o.lane == "loop")
    sql = [r.sql for r in samples.requests]
    loads = [r.loads for r in samples.requests]
    suggestions = []
    if max(sql) == 0 and case.max_sql != 0:
        suggestions.append(
            "No SQL was captured. Check instrumentation or explicitly set max_sql=0 for a no-query path."
        )
    if samples.repeated:
        suggestions.append(
            "Review repeated SELECTs at the same site within a request. Consider batching or eager loading."
        )
    if blocking:
        if any(o.migration == "eligible" for o in observations):
            suggestions.append(
                "Review the proposed async Core diff with segretrace plan before applying it."
            )
        if any(
            o.mode == "sync" and o.lane == "loop" and o.migration != "eligible"
            for o in observations
        ):
            suggestions.append(
                "Use an async driver or move the complete synchronous operation, including its session and transaction, into a worker."
            )
    if case.max_sql is not None and max(sql) > case.max_sql:
        suggestions.append(
            "Check for redundant reads, empty inputs and opportunities to batch lookups."
        )
    if case.max_orm_loads is not None and max(loads) > case.max_orm_loads:
        suggestions.append(
            "Project only the required columns or filter and rank rows in SQL before loading ORM instances."
        )
    return PathResult(
        label=label,
        requests=len(sql),
        control_p95_ms=_p95(samples.control),
        traced_p95_ms=_p95(samples.traced),
        sql=sum(sql),
        peak_sql=max(sql),
        sql_limit=case.max_sql,
        orm_loads=sum(loads),
        peak_orm_loads=max(loads),
        orm_limit=case.max_orm_loads,
        sync_on_loop=blocking,
        observations=tuple(observations),
        suggestions=tuple(suggestions),
    )


async def stress(
    root: str | Path,
    scenarios: Mapping[str, Scenario],
    *,
    requests=100,
    concurrency=4,
    output: str | Path | None = None,
) -> StressReport:
    """Compare one untraced and one traced batch with a serial reference for each path.

    Provide a disposable local application. Operations must finish their own child tasks.
    The returned data never includes response bodies. A mismatch aborts the comparison.
    """
    cases = dict(scenarios)
    if not cases or type(requests) is not int or not len(cases) <= requests <= 100_000:
        raise ValueError("Provide at least one request per scenario and at most 100000 per batch")
    if type(concurrency) is not int or not 1 <= concurrency <= min(requests, 512):
        raise ValueError("Concurrency must be between 1 and the smaller of requests and 512")
    if any(
        not isinstance(k, str)
        or not k.strip()
        or not k.isprintable()
        or len(k) > 256
        or not isinstance(v, Scenario)
        for k, v in cases.items()
    ):
        raise ValueError("Use a static printable label of up to 256 characters for each Scenario")
    if output is not None and Path(output).exists():
        raise FileExistsError("Choose a fresh trace output path")
    if not _guard.acquire(blocking=False):
        raise RuntimeError("Another stress run is active in this process")
    try:
        with TemporaryDirectory() as directory:
            path = Path(output) if output is not None else Path(directory) / "trace.jsonl"
            return await _run(root, cases, requests, concurrency, path)
    finally:
        _guard.release()


async def _run(root, cases, requests, concurrency, path):
    labels = tuple(cases)
    samples = {label: _Samples() for label in labels}
    scopes = {}
    reference = {label: _digest(await case.run()) for label, case in cases.items()}

    async def batch(traced):
        indexes = iter(range(requests))

        async def worker():
            for index in indexes:
                label = labels[index % len(labels)]
                case, data = cases[label], samples[label]
                start = perf_counter_ns()
                if traced:
                    request = _Request(label)
                    data.requests.append(request)
                    token = _active.set(request)
                    try:
                        with origin(label) as scope:
                            scopes[scope] = request
                            result = await case.run()
                    finally:
                        _active.reset(token)
                    data.traced.append(perf_counter_ns() - start)
                else:
                    result = await case.run()
                    data.control.append(perf_counter_ns() - start)
                if _digest(result) != reference[label]:
                    raise ValueError(f"Response changed in scenario {label}")
                await asyncio.sleep(0)

        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(worker()) for _ in range(concurrency)]
        if any(task.cancelled() for task in tasks):
            raise ValueError("A scenario was cancelled before the batch completed")

    await batch(False)
    with capture(root, output=path) as log:
        event.listen(Session, "loaded_as_persistent", _loaded)
        try:
            await batch(True)
        finally:
            event.remove(Session, "loaded_as_persistent", _loaded)
    unattributed = 0
    cancelled = 0
    proposal = plan(root, path)
    findings = {f.site.id: f for f in proposal.findings}

    def records():
        nonlocal unattributed, cancelled
        for item in read_trace(path):
            if isinstance(item, Execution):
                cancelled += item.outcome == "cancelled"
                request = scopes.get(item.scope_id)
                if request is None or request.label != item.origin:
                    unattributed += 1
                else:
                    request.sql += 1
                    finding = findings.get(item.site_id)
                    samples[request.label].add(item, finding.site if finding else None)
            yield item

    def repeated(item):
        request = scopes.get(item.scope_id)
        if request is not None and request.label == item.origin:
            samples[request.label].repeated = True

    review = _audit(
        root,
        records(),
        slow_ms=100.0,
        repeat_threshold=5,
        max_groups=max(50_000, requests * 2),
        on_repeated=repeated,
    )
    paths = tuple(_result(label, case, samples[label], findings) for label, case in cases.items())
    signals = Counter()
    for issue in review.issues:
        signals[issue.category] += issue.occurrences
    if cancelled:
        signals["cancelled"] = cancelled
    diagnostics = tuple(dict.fromkeys((*proposal.diagnostics, *review.diagnostics)))
    passed = not (
        review.unmatched
        or review.dropped
        or unattributed
        or diagnostics
        or signals["execution_error"]
        or signals["incomplete"]
        or cancelled
        or any(p.suggestions for p in paths)
    )
    return StressReport(
        requests_per_batch=requests,
        concurrency=concurrency,
        paths=paths,
        recorded=log.recorded,
        unmatched=review.unmatched,
        dropped=review.dropped,
        unattributed=unattributed,
        signals=dict(signals),
        diagnostics=diagnostics,
        eligible_edits=len(proposal.edits),
        passed=passed,
    )
