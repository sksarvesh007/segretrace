"""Reproducible generated sources and trace workloads with independent expected labels."""

import argparse
import hashlib
import json
import platform
import resource
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from time import perf_counter

from segretrace import Execution, plan, scan
from segretrace.analysis.rewrite import recipes, render
from segretrace.analysis.scan import scan_source

HEADER = """from sqlalchemy import Column, Integer, MetaData, Table, create_engine, select
items = Table("items", MetaData(), Column("id", Integer, primary_key=True))
"""
BODY = """
async def read_{key}(url):
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            result = connection.execute(select(items))
            return result.all()
    finally:
        engine.dispose()
"""
# Changes are applied to the input only. The expected outcome is independent of the rule.
CASES = [
    ("select(items)", "select(items)", True),
    ("select(items)", "select(items).order_by(items.c.id)", True),
    ("select(items)", "select(\n                items\n            )", True),
    ("connection", "café", True),
    ("create_engine(url)", "create_engine(url, echo=True)", False),
    ("result.all()", "result", False),
    ("connection.execute", "connection.stream", False),
    ("select(items)", "select(items).with_for_update()", False),
    ("select(items)", "select(items).where(items.c.id == 1)", False),
    ("async def", "def", False),
    ("engine.dispose()", "release(engine)", False),
    ("result.all()", "result.first()", False),
]


def generate(seed, start, count):
    functions = []
    expected = set()
    for i in range(start, start + count):
        key = hashlib.sha256(f"{seed}/{i}".encode()).hexdigest()[:16]
        original, replacement, eligible = CASES[int(key[:8], 16) % len(CASES)]
        functions.append(BODY.format(key=key).replace(original, replacement))
        if eligible:
            expected.add(f"read_{key}")
    return (HEADER + "".join(functions)).encode(), expected


def source_shard(args):
    seed, start, count = args
    data, expected = generate(seed, start, count)
    sites = scan_source("workload.py", data)
    available = recipes(data)
    actual = {site.function for site in sites if site.span in available}
    if expected != actual or len(sites) != count:
        raise AssertionError((seed, start, expected ^ actual))
    result = render(data, list(available.values())) if available else data
    if recipes(result):
        raise AssertionError(f"Non-idempotent shard at {start}")
    return {
        "start": start,
        "count": count,
        "eligible": len(expected),
        "hash": hashlib.sha256(data + b"\0" + result).hexdigest(),
    }


def source_run(count, seed, workers):
    shards = [(seed, i, min(count - i, 50)) for i in range(0, count, 50)]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(source_shard, shards))


def synthetic_event(site, **changes):
    values = {
        "invocation": "1",
        "site_id": site.id,
        "adapter": "sqlalchemy",
        "backend": "postgresql",
        "driver": "psycopg",
        "mode": "sync",
        "lane": "loop",
        "operation": "SELECT",
        "outcome": "ok",
        "duration_ns": 100,
    }
    values.update(changes)
    return Execution(**values)


def trace_run(count, seed):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "sample.py").write_text(HEADER + BODY.format(key="control"))
        (site,) = scan(root).sites
        aggregate = hashlib.sha256()
        elapsed = 0

        def records():
            nonlocal elapsed
            for index in range(count):
                duration = (seed + 7919 * index) % 1_000_003
                event = synthetic_event(site, invocation=str(index), duration_ns=duration)
                payload = event.model_dump_json().encode()
                aggregate.update(payload)
                elapsed += duration
                yield Execution.model_validate_json(payload)

        report = plan(root, records())
        (finding,) = report.findings
        assert finding.observations == count and finding.elapsed_ns == elapsed
        assert report.edits and not report.unmatched
        return aggregate.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sources", type=int, default=1000)
    parser.add_argument("--events", type=int, default=0)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args()
    if min(args.sources, args.events) < 0 or args.workers < 1:
        parser.error("Counts must be nonnegative and workers must be positive")
    started = perf_counter()
    shards = source_run(args.sources, args.seed, args.workers) if args.sources else []
    source_time = perf_counter() - started
    summary = {
        "version": 1,
        "seed": args.seed,
        "sources": args.sources,
        "workers": args.workers,
        "eligible": sum(s["eligible"] for s in shards),
        "source_hash": hashlib.sha256(json.dumps(shards, sort_keys=True).encode()).hexdigest(),
        "synthetic_events": args.events,
        "trace_hash": trace_run(args.events, args.seed) if args.events else None,
        "database_queries": 0,
        "python": platform.python_version(),
        "source_seconds": round(source_time, 3),
        "total_seconds": round(perf_counter() - started, 3),
        "parent_peak_mb": round(
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            / (1024**2 if sys.platform == "darwin" else 1024),
            1,
        ),
    }
    print(json.dumps(summary, sort_keys=True))
    if args.manifest:
        with args.manifest.open("x") as stream:
            json.dump({**summary, "shards": shards}, stream, sort_keys=True, indent=2)


if __name__ == "__main__":
    main()
