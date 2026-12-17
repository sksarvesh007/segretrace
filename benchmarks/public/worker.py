"""One fresh interpreter per batch so a control never has Segretrace listeners."""

import hashlib
import json
import math
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from importlib.metadata import version
from pathlib import Path
from time import perf_counter_ns

from sqlalchemy import Engine, event
from workloads import APPS, instrument_blog

from segretrace import Execution, audit, capture, plan, read_trace


def evidence(root, log, trace, expected):
    start = perf_counter_ns()
    report = plan(root, trace)
    duration = perf_counter_ns() - start
    review = audit(root, trace)
    modes = Counter()
    for record in read_trace(trace):
        if isinstance(record, Execution):
            assert record.operation == "SELECT" and record.outcome == "ok"
            modes[f"{record.mode}/{record.lane}"] += 1
    matches = sum(f.observations for f in report.findings)
    assert matches + report.unmatched == log.recorded == expected == modes.total()
    assert not report.dropped and not report.edits and not report.diagnostics
    assert review.unmatched == report.unmatched and review.executions == expected
    signals = Counter()
    for issue in review.issues:
        signals[issue.category] += issue.occurrences
    assert signals["sync_on_loop"] == modes["sync/loop"]
    return {
        "signals": signals,
        "plan_ms": round(duration / 1e6, 3),
        "bytes": trace.stat().st_size,
        "recorded": log.recorded,
        "matched": matches,
        "unmatched": report.unmatched,
        "dropped": report.dropped,
        "edits": len(report.edits),
        "mode_lane": modes,
        "observed": [
            {
                "path": f.site.path,
                "line": f.site.span[0],
                "function": f.site.function,
                "reason": f.reason,
                "sql": f.observations,
            }
            for f in sorted(report.findings, key=lambda f: f.site.id)
            if f.observations
        ],
    }


def run(name, traced, count, concurrency):
    if not __debug__:
        raise RuntimeError("Assertions are required for benchmark validation")
    with tempfile.TemporaryDirectory() as tmp, APPS[name](Path(tmp)) as (root, request, validate):
        calls = 0

        def counter(*args):
            nonlocal calls
            calls += 1

        # Calibrate SQL fan-out without introducing this listener into the timed runs.
        event.listen(Engine, "before_cursor_execute", counter)
        for _ in range(20):
            response = request()
            assert response.status_code == 200
            reference = validate(response)
        event.remove(Engine, "before_cursor_execute", counter)
        per_request = 3 if name == "template" else 1
        # Flaskr uses one direct SQLite execute per anonymous index request.
        assert calls == (0 if name == "flaskr" else 20 * per_request)
        trace = Path(tmp, "events.jsonl")

        def batch(size):
            samples = []
            for _ in range(size):
                before = perf_counter_ns()
                response = request()
                samples.append(perf_counter_ns() - before)
                assert response.status_code == 200 and validate(response) == reference
            return samples

        setup = perf_counter_ns()
        with capture(root, output=trace) if traced else nullcontext() as log:
            if traced and name == "flaskr":
                instrument_blog(log)
            start = perf_counter_ns()
            if concurrency == 1:
                samples = batch(count)
            else:
                size, extra = divmod(count, concurrency)
                sizes = [size + (i < extra) for i in range(concurrency)]
                with ThreadPoolExecutor(max_workers=concurrency) as pool:
                    samples = [t for group in pool.map(batch, sizes) for t in group]
            assert len(samples) == count
            end = perf_counter_ns()
        closed = perf_counter_ns()
        samples.sort()
        result = {
            "traced": traced,
            "requests": count,
            "response_sha256": hashlib.sha256(reference).hexdigest(),
            "setup_ms": round((start - setup) / 1e6, 3),
            "drain_ms": round((closed - end) / 1e6, 3),
            "wall_ms": round((end - start) / 1e6, 3),
            "rps": round(count * 1e9 / (end - start), 2),
            **{f"p{p}_ms": samples[math.ceil(count * p / 100) - 1] / 1e6 for p in (50, 95, 99)},
        }
        if traced:
            result.update(evidence(root, log, trace, count * per_request))
        return result


if __name__ == "__main__":
    name, mode, count, concurrency = sys.argv[1:]
    result = run(name, mode == "traced", int(count), int(concurrency))
    libraries = ["sqlalchemy", "pydantic", "fastapi", "httpx"]
    libraries += {
        "flaskr": ["flask"],
        "template": ["sqlmodel", "psycopg"],
        "webui-after": ["aiosqlite"],
    }.get(name, [])
    print(json.dumps({"versions": {lib: version(lib) for lib in libraries}, **result}))
