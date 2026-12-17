"""PostgreSQL load test with bounded fan-out, latency histograms and trace verification."""

import argparse
import asyncio
import json
import math
import os
import platform
import resource
import statistics
import sys
import tempfile
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from time import perf_counter

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from segretrace import capture, plan
from tests.lab import cluster

ROOT = Path(__file__).resolve().parent
QUERY = text("SELECT CAST(:user_id AS bigint)")


class Latency:
    """100 µs bins through 60 seconds, bounded even on arbitrarily long runs."""

    def __init__(self):
        self.counts = Counter()

    def record(self, seconds):
        self.counts[min(600_000, math.ceil(seconds * 10_000))] += 1

    def percentile(self, percent):
        target = math.ceil(self.counts.total() * percent / 100)
        for value, count in sorted(self.counts.items()):
            target -= count
            if target <= 0:
                return value / 10
        return 0


async def run_batch(engine, requests, concurrency, users):
    counter = iter(range(requests))
    responses, waits, lag = Latency(), Latency(), Latency()
    errors = Counter()
    active = peak = 0

    async def worker():
        nonlocal active, peak
        for index in counter:
            user_id = index % users
            started = perf_counter()
            active += 1
            peak = max(peak, active)
            try:
                async with engine.connect() as connection:
                    waits.record(perf_counter() - started)
                    result = await connection.execute(QUERY, {"user_id": user_id})
                    if result.scalar_one() != user_id:
                        errors["unexpected_result"] += 1
            except Exception as exc:  # noqa: BLE001
                errors[type(exc).__name__] += 1
            finally:
                active -= 1
                responses.record(perf_counter() - started)

    async def heartbeat():
        while True:
            start = perf_counter()
            await asyncio.sleep(0.01)
            lag.record(max(0.0, perf_counter() - start - 0.01))

    started = perf_counter()
    beat = asyncio.create_task(heartbeat())
    try:
        await asyncio.gather(*(worker() for _ in range(min(concurrency, requests))))
    finally:
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)
    duration = perf_counter() - started
    return {
        "seconds": round(duration, 3),
        "requests_per_second": round(requests / duration, 1),
        "peak_requests": peak,
        "errors": dict(errors),
        "pool_wait_p95_ms": waits.percentile(95),
        "loop_lag_p99_ms": lag.percentile(99),
        **{f"p{p}_ms": responses.percentile(p) for p in (50, 95, 99)},
    }


async def benchmark(url, args, root):
    engine = create_async_engine(url, pool_size=args.pool_size, max_overflow=0, pool_timeout=10)
    runs = []
    try:
        warmup = await run_batch(engine, args.pool_size * 5, args.pool_size, args.users)
        if warmup["errors"]:
            raise RuntimeError(f"Warm-up failed: {warmup['errors']}")
        for iteration in range(args.repeats):
            for traced in (False, True) if iteration % 2 == 0 else (True, False):
                path = root / f"{iteration}.trace.jsonl"
                manager = (
                    capture(ROOT, output=path, queue_size=args.queue_size)
                    if traced
                    else nullcontext()
                )
                start = perf_counter()
                with manager as session:
                    metrics = await run_batch(engine, args.requests, args.concurrency, args.users)
                metrics.update(
                    traced=traced,
                    iteration=iteration,
                    wall_seconds=round(perf_counter() - start, 3),
                    checked_out=engine.pool.checkedout(),
                )
                if traced:
                    report = plan(ROOT, path)
                    metrics.update(
                        recorded=session.recorded,
                        dropped=report.dropped,
                        unmatched=report.unmatched,
                        bytes=path.stat().st_size,
                        db_ms=round(sum(f.elapsed_ns for f in report.findings) / 1e6, 2),
                    )
                    path.unlink()
                runs.append(metrics)
    finally:
        await engine.dispose()
    p95 = [
        statistics.median(row["p95_ms"] for row in runs if row["traced"] == traced)
        for traced in (False, True)
    ]
    overhead = round(100 * (p95[1] / p95[0] - 1), 2)
    ok = all(
        not row["errors"]
        and row["checked_out"] == 0
        and (
            not row["traced"]
            or (row["recorded"] == args.requests and not row["unmatched"] and not row["dropped"])
        )
        for row in runs
    )
    if args.max_overhead is not None:
        ok &= overhead <= args.max_overhead
    return {
        "version": 1,
        "python": platform.python_version(),
        "machine": platform.machine(),
        "settings": vars(args),
        "runs": runs,
        "passed": ok,
        "median_p95_overhead_pct": overhead,
        "peak_mb": round(
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            / (1024**2 if sys.platform == "darwin" else 1024),
            1,
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=5200)
    parser.add_argument("--users", type=int, default=5200)
    parser.add_argument("--concurrency", type=int, default=64)
    parser.add_argument("--pool-size", type=int, default=12)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--queue-size", type=int, default=4096)
    parser.add_argument("--max-overhead", type=float, help="Optional p95 overhead gate, in percent")
    parser.add_argument(
        "--external",
        action="store_true",
        help="Use SEGRETRACE_BENCH_URL instead of a temporary cluster",
    )
    args = parser.parse_args()
    if (
        min(
            args.requests,
            args.users,
            args.concurrency,
            args.pool_size,
            args.repeats,
            args.queue_size,
        )
        < 1
    ):
        parser.error("Load parameters must be positive")
    if args.external and not os.environ.get("SEGRETRACE_BENCH_URL", "").startswith(
        "postgresql+psycopg://"
    ):
        parser.error("Expected a PostgreSQL Psycopg 3 URL in SEGRETRACE_BENCH_URL")
    database = nullcontext(os.environ["SEGRETRACE_BENCH_URL"]) if args.external else cluster()
    with database as url, tempfile.TemporaryDirectory() as directory:
        result = asyncio.run(benchmark(url, args, Path(directory)))
    print(json.dumps(result, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
