"""Benchmark pinned public HTTP workloads, with one control and one traced run per pair."""

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
from pathlib import Path

from .projects import prepare
from .scan import TARGETS

LANES = {
    "template": "sync/worker",
    "flaskr": "sync/sync",
    "webui-before": "sync/loop",
    "webui-after": "async/loop",
    "webui-fanout": "async/loop",
    "webui-batched": "async/loop",
    "fastapi": "sync/worker",
    "django-cache": "sync/sync",
}


def summarize(name, runs):
    if len({r["response_sha256"] for r in runs}) != 1:
        raise ValueError(f"{name} response parity failed")
    traced = [r for r in runs if r["traced"]]
    if any(r["mode_lane"] != {LANES[name]: r["recorded"]} for r in traced):
        raise ValueError(f"Unexpected execution context in {name}")
    medians = {
        label: {
            metric: statistics.median(r[metric] for r in runs if r["traced"] == flag)
            for metric in ("p50_ms", "p95_ms", "p99_ms", "rps")
        }
        for label, flag in (("baseline", False), ("traced", True))
    }
    overhead = medians["traced"]["p95_ms"] / medians["baseline"]["p95_ms"] - 1
    target = {
        "django-cache": "django",
        "flaskr": "flask",
        "webui-fanout": "webui-after",
        "webui-batched": "webui-after",
    }
    return {
        "name": name,
        "revision": TARGETS[target.get(name, name)][1],
        "local_modification": "reuse_parent_ids" if name == "webui-batched" else None,
        "system": f"{platform.system()} {platform.machine()} Python {platform.python_version()}",
        "medians": medians,
        "p95_change_pct": round(overhead * 100, 2),
        "totals": {
            key: sum(r[key] for r in traced)
            for key in ("requests", "recorded", "matched", "unmatched", "dropped", "edits", "bytes")
        },
        "runs": runs,
    }


def benchmark(name, pairs, requests, concurrency, source=None):
    runs = []
    with prepare(name) as (cwd, python, env):
        if source is not None:
            if not (source / "segretrace" / "__init__.py").is_file():
                raise ValueError("Expected the source directory containing segretrace")
            env["PYTHONPATH"] = str(source.resolve()) + os.pathsep + env["PYTHONPATH"]
        for index in range(pairs):
            for mode in ("control", "traced") if index % 2 == 0 else ("traced", "control"):
                print(f"{name} pair {index + 1}/{pairs}, {mode}", file=sys.stderr)
                data = subprocess.check_output(
                    [
                        python,
                        Path(__file__).with_name("worker.py"),
                        name,
                        mode,
                        str(requests),
                        str(concurrency),
                    ],
                    cwd=cwd,
                    env=env,
                    text=True,
                )
                runs.append(json.loads(data.splitlines()[-1]))
    return {"concurrency": concurrency, **summarize(name, runs)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", nargs="*", help=", ".join(LANES))
    parser.add_argument("--source", type=Path, help="Test an alternate Segretrace src directory")
    parser.add_argument("--pairs", type=int, default=4)
    parser.add_argument("--requests", type=int, default=1300, help="Per batch")
    parser.add_argument("--concurrency", type=int, default=1, help="Client threads for template")
    args = parser.parse_args()
    if min(args.requests, args.pairs) < 1 or not set(args.targets).issubset(LANES):
        parser.error("Use valid targets and positive counts")
    if not 1 <= args.concurrency <= args.requests:
        parser.error("Concurrency must be between 1 and requests")
    if args.concurrency > 1 and args.targets != ["template"]:
        parser.error("Select template alone for concurrent requests")
    folder_digest = None
    for name in args.targets or LANES:
        result = benchmark(name, args.pairs, args.requests, args.concurrency, args.source)
        if name in ("webui-fanout", "webui-batched"):
            digest = result["runs"][0]["response_sha256"]
            if folder_digest is not None and digest != folder_digest:
                raise ValueError("Parent lookup comparison changed the response")
            folder_digest = digest
        print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
