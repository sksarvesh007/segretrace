"""Cold and warm static discovery on a deterministic source tree."""

import argparse
import json
import resource
import sys
import tempfile
from pathlib import Path
from time import perf_counter

from segretrace import scan
from segretrace.analysis.scan import scan_source

from .corpus import generate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=200)
    parser.add_argument("--functions", type=int, default=50)
    args = parser.parse_args()
    if min(args.files, args.functions) < 1:
        parser.error("Counts must be positive")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        lines = 0
        for n in range(args.files):
            data, _ = generate(42, n * args.functions, args.functions)
            (root / f"workload_{n}.py").write_bytes(data)
            lines += data.count(b"\n")
        scan_source.cache_clear()
        start = perf_counter()
        cold = scan(root)
        split = perf_counter()
        warm = scan(root)
        end = perf_counter()
        assert cold == warm and len(cold.sites) == args.files * args.functions
        print(
            json.dumps(
                {
                    "files": cold.files,
                    "lines": lines,
                    "sites": len(cold.sites),
                    "cold_seconds": round(split - start, 3),
                    "warm_seconds": round(end - split, 3),
                    "cache_hits": scan_source.cache_info().hits,
                    "peak_mb": round(
                        resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                        / (1024**2 if sys.platform == "darwin" else 1024),
                        1,
                    ),
                }
            )
        )


if __name__ == "__main__":
    main()
