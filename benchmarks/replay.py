"""Exercise bounded streaming audit over interleaved synthetic requests in real files."""

import argparse
import json
import platform
import resource
import sys
import tempfile
from pathlib import Path
from time import perf_counter

from segretrace import Execution, audit, read_shards, scan
from segretrace.models import Summary
from segretrace.tracing.storage import encode, exclusive


def write_shard(path, site_id, scopes, window):
    base = Execution(
        invocation="0",
        site_id=site_id,
        origin="GET /items",
        adapter="sqlite3",
        backend="sqlite",
        driver="sqlite3",
        mode="sync",
        lane="worker",
        operation="SELECT",
        duration_ns=1,
        outcome="ok",
    )
    calls = 0
    with exclusive(path) as stream:
        # Reuse the same IDs across shards to check that summaries reset correlation.
        for start in range(0, scopes, window):
            for step in range(8):
                for group in range(start, min(scopes, start + window)):
                    # Every other request makes only two calls and must stay unflagged.
                    if group % 2 and step >= 2:
                        continue
                    calls += 1
                    event = base.model_copy(
                        update={
                            "invocation": str(calls),
                            "scope_id": f"{group:032x}",
                            "duration_ns": step + 1,
                        }
                    )
                    stream.write(encode(event))
        stream.write(encode(Summary(recorded=calls, dropped=0)))


def benchmark(shards=4, scopes=50_000, window=1_000):
    if min(shards, scopes, window) < 1 or scopes % 2 or window > 50_000:
        raise ValueError("Expected positive counts, even scopes per shard and a window up to 50000")
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        (root / "calls.py").write_text("def fetch(db): return db.execute('SELECT 1')")
        (site,) = scan(root).sites
        paths = [root / f"{i}.jsonl" for i in range(shards)]
        start = perf_counter()
        for path in paths:
            write_shard(path, site.id, scopes, window)
        written = perf_counter()
        report = audit(root, read_shards(paths))
        end = perf_counter()
        (issue,) = report.issues
        if (
            report.executions != scopes * shards * 5
            or report.unmatched
            or report.dropped
            or issue.site != site
            or issue.category != "repeated_read"
            or issue.occurrences != scopes * shards * 4
            or issue.max_duration_ns != 8
            or issue.max_reads_per_scope != 8
            or bool(report.diagnostics) != (scopes > 50_000)
        ):
            raise AssertionError("Unexpected streaming audit result")
        return {
            "system": f"{platform.system()} {platform.machine()} Python {platform.python_version()}",
            "shards": shards,
            "scopes_per_shard": scopes,
            "interleaved_scopes": window,
            "synthetic_events": report.executions,
            "database_queries": 0,
            "dropped": report.dropped,
            "unmatched": report.unmatched,
            "diagnostics": report.diagnostics,
            "flagged_reads": issue.occurrences,
            "max_reads_per_scope": issue.max_reads_per_scope,
            "bytes": sum(path.stat().st_size for path in paths),
            "generate_write_seconds": round(written - start, 3),
            "read_audit_seconds": round(end - written, 3),
            "events_per_second": round(report.executions / (end - written)),
            "peak_mib": round(
                resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                / (1024**2 if sys.platform == "darwin" else 1024),
                1,
            ),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shards", type=int, default=4)
    parser.add_argument("--scopes", type=int, default=50_000, help="Even request count per shard")
    parser.add_argument("--window", type=int, default=1_000, help="Interleaved requests per window")
    args = parser.parse_args()
    print(json.dumps(benchmark(args.shards, args.scopes, args.window)))


if __name__ == "__main__":
    main()
