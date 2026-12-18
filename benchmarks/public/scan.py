"""Stream public archives, extracting only regular Python files for static analysis."""

import argparse
import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from pathlib import Path, PurePosixPath
from time import perf_counter

from segretrace import scan
from segretrace.analysis.scan import scan_source
from tests.integration.upstream import REVISION

TARGETS = {
    "django": ("django/django", "5.2.12", "django"),
    "fastapi": ("fastapi/fastapi", "0.119.1", "fastapi"),
    "template": ("fastapi/full-stack-fastapi-template", REVISION, "backend/app"),
    "flask": ("pallets/flask", "3.1.2", "src/flask"),
    "sqlalchemy": ("sqlalchemy/sqlalchemy", "rel_2_0_45", "lib/sqlalchemy"),
    "webui-before": ("open-webui/open-webui", "v0.8.12", "backend/open_webui"),
    "webui-after": ("open-webui/open-webui", "v0.9.0", "backend/open_webui"),
    "prefect": ("PrefectHQ/prefect", "5d7d5eb6079b56162d99007c67fba887407d5b21", "src/prefect"),
    "mlflow": ("mlflow/mlflow", "fd2d9861fa52eeca178825c871d5d29fbb3b95c4", "mlflow"),
}


def extract(stream, folder, root):
    hashes = {}
    total = 0
    with tarfile.open(fileobj=stream, mode="r|gz", bufsize=1024 * 128) as archive:
        for entry in archive:
            path = PurePosixPath(entry.name)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("Unsafe archive path")
            path = PurePosixPath(*path.parts[1:])
            if not (entry.isfile() and path.suffix == ".py" and path.is_relative_to(folder)):
                continue
            total += entry.size
            if total > 128 * 1024**2:
                raise ValueError("Source size limit exceeded")
            data = archive.extractfile(entry).read()
            relative = path.relative_to(folder)
            target = root / relative
            target.parent.mkdir(exist_ok=True, parents=True)
            with target.open("xb") as handle:
                handle.write(data)
            hashes[str(relative)] = hashlib.sha256(data).hexdigest()
    if not hashes:
        raise ValueError(f"No Python sources in {folder}")
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def download_tree(repo, revision, folder, root):
    url = f"https://codeload.github.com/{repo}/tar.gz/{revision}"
    with subprocess.Popen(
        ["curl", "-qfsSL", "--max-time", "240", url], stdout=subprocess.PIPE
    ) as download:
        tree = extract(download.stdout, folder, root)
        # Consume the archive trailer before waiting for curl.
        while download.stdout.read(65536):
            pass
        if download.wait():
            raise RuntimeError(f"Failed to fetch {url}")
    return tree


def measure(name):
    repo, revision, folder = TARGETS[name]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        tree = download_tree(repo, revision, folder, root)
        scan_source.cache_clear()
        start = perf_counter()
        first = scan(root)
        end = perf_counter()
        second = scan(root)
        elapsed = perf_counter() - end
        if first != second:
            raise ValueError(f"Non-repeatable scan of {name}")
        return {
            "name": name,
            "repo": repo,
            "revision": revision,
            "folder": folder,
            "tree_sha256": tree,
            "files": first.files,
            "sites": len(first.sites),
            "mode": Counter(s.mode for s in first.sites),
            "in_coroutine": sum(s.coroutine for s in first.sites),
            "diagnostics": first.diagnostics,
            "first_ms": round((end - start) * 1000, 2),
            "repeat_ms": round(elapsed * 1000, 2),
            "repeat_cache_hits": scan_source.cache_info().hits,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", nargs="*", help=", ".join(TARGETS))
    args = parser.parse_args()
    for name in args.targets or TARGETS:
        if name not in TARGETS:
            parser.error(f"Unknown target {name}")
        print(f"Scanning {name}", file=sys.stderr)
        print(json.dumps(measure(name)), flush=True)


if __name__ == "__main__":
    main()
