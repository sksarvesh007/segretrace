"""Compare scanner versions on checksum-pinned subsets of repos above 50,000 stars."""

import argparse
import hashlib
import json
import platform
import statistics
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from .scan import download_tree

MANIFEST = json.loads(Path(__file__).with_suffix(".json").read_text())
SOURCE = Path(__file__).resolve().parents[2] / "src"


def verify_stars(target, refresh):
    if refresh:
        url = f"https://api.github.com/repos/{target['repo']}"
        response = json.loads(subprocess.check_output(["curl", "-qfsSL", "--max-time", "30", url]))
        target = dict(
            target,
            stars=response["stargazers_count"],
            checked_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
    if target["stars"] <= 50_000:
        raise ValueError(f"{target['repo']} does not exceed 50,000 stars")
    return target


def measure(source, root, rounds):
    worker = Path(__file__).with_name("scan_worker.py")
    return json.loads(
        subprocess.check_output([sys.executable, "-I", worker, source, root, str(rounds)])
    )


def median(result, metric):
    return statistics.median(sample[metric] for sample in result["samples"])


def comparison(target, current, baseline=None):
    row = {**target, "current": current}
    if baseline is not None:
        if baseline["inventory_sha256"] != current["inventory_sha256"]:
            raise ValueError(f"Inventory mismatch in {target['repo']}")
        row["baseline"] = baseline
        row["speedup"] = {
            metric: round(median(baseline, metric) / median(current, metric), 3)
            for metric in ("cold_ms", "repeat_ms")
        }
    return row


def report(rows):
    results = [row["current"] for row in rows.values()]
    totals = {
        "files": sum(r["files"] for r in results),
        "sites": sum(r["sites"] for r in results),
        "diagnostics": sum(len(r["diagnostics"]) for r in results),
    }
    if all("baseline" in row for row in rows.values()):
        for metric in ("cold_ms", "repeat_ms"):
            before = sum(median(r["baseline"], metric) for r in rows.values())
            after = sum(median(r, metric) for r in results)
            totals[metric] = {
                "baseline": round(before, 3),
                "current": round(after, 3),
                "speedup": round(before / after, 3),
            }
    return {
        "system": f"{platform.system()} {platform.machine()} Python {platform.python_version()}",
        "scanner_sha256": hashlib.sha256(
            (SOURCE / "segretrace/analysis/scan.py").read_bytes()
        ).hexdigest(),
        "totals": totals,
        "targets": rows,
    }


def benchmark(targets, rounds, baseline_src=None, refresh=False):
    rows = {}
    for name in targets:
        target = verify_stars(MANIFEST[name], refresh)
        print(f"Checking {target['repo']} at {target['revision']}", file=sys.stderr)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tree = download_tree(target["repo"], target["revision"], target["folder"], root)
            if tree != target["tree_sha256"]:
                raise ValueError(f"Source hash mismatch in {name}")
            baseline = measure(baseline_src, root, rounds) if baseline_src else None
            current = measure(SOURCE, root, rounds)
            rows[name] = comparison(target, current, baseline)
    return report(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", nargs="*", help=", ".join(MANIFEST))
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument(
        "--baseline-src", type=Path, help="Compare with a trusted earlier src directory"
    )
    parser.add_argument(
        "--refresh-stars", action="store_true", help="Recheck selection via GitHub API"
    )
    args = parser.parse_args()
    if args.rounds < 1 or not set(args.targets).issubset(MANIFEST):
        parser.error("Expected a positive round count and known targets")
    print(
        json.dumps(
            benchmark(args.targets or MANIFEST, args.rounds, args.baseline_src, args.refresh_stars),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
