"""Time one scanner version on a prepared source tree without importing the application."""

import hashlib
import json
import resource
import sys
from pathlib import Path
from time import perf_counter_ns


def measure(package, root, rounds):
    sys.path.insert(0, str(package.resolve(strict=True)))
    import segretrace
    from segretrace.analysis.scan import scan, scan_source

    if not Path(segretrace.__file__).resolve().is_relative_to(package.resolve()):
        raise RuntimeError("Unexpected scanner origin")
    samples = []
    expected = None
    for _ in range(rounds):
        scan_source.cache_clear()
        start = perf_counter_ns()
        first = scan(root)
        mid = perf_counter_ns()
        repeated = scan(root)
        end = perf_counter_ns()
        fingerprint = hashlib.sha256(first.json_line().encode()).hexdigest()
        if first != repeated or (expected and fingerprint != expected):
            raise ValueError("Scanner decisions changed between passes")
        expected = fingerprint
        samples.append(
            {
                "cold_ms": round((mid - start) / 1e6, 3),
                "repeat_ms": round((end - mid) / 1e6, 3),
                "hits": scan_source.cache_info().hits,
            }
        )
    return {
        "files": first.files,
        "sites": len(first.sites),
        "diagnostics": list(first.diagnostics),
        "inventory_sha256": expected,
        "samples": samples,
        "peak_mib": round(
            resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            / (1024**2 if sys.platform == "darwin" else 1024),
            1,
        ),
    }


if __name__ == "__main__":
    print(json.dumps(measure(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]))))
