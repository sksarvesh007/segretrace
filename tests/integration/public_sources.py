"""Scan pinned files without importing them. Optionally run PostgreSQL examples."""

import argparse
import ast
import asyncio
import io
import json
import runpy
import subprocess
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from segretrace import apply, capture, plan
from segretrace.analysis.rewrite import recipes
from segretrace.analysis.scan import scan_source
from segretrace.models import digest
from tests.lab import cluster, connect, seed


def check_native(data):
    """Run the actual upstream sample with the lab's Psycopg connection."""
    with cluster() as pg, tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "basic.py"
        path.write_bytes(data)
        output = io.StringIO()
        engine = create_async_engine(pg, poolclass=NullPool)
        with (
            patch("sqlalchemy.ext.asyncio.create_async_engine", return_value=engine),
            redirect_stdout(output),
            capture(directory) as log,
        ):
            runpy.run_path(str(path))
        buffered, *streamed = map(ast.literal_eval, output.getvalue().splitlines())
        assert buffered == streamed == [(1, "some name 1"), (2, "some name 2")]
        report = plan(directory, log)
        assert not report.edits and not report.dropped
        assert {(e.mode, e.lane, e.outcome) for e in log.events} == {("async", "loop", "ok")}
        observed = [f for f in report.findings if f.observations]
        assert all(f.reason == "already_async" for f in observed)
        assert sorted(f.site.method for f in observed) == ["execute", "execute", "stream"]
        assert log.recorded == report.unmatched + sum(f.observations for f in observed)
        print(
            f"Upstream Core: {log.recorded} SQL, {report.unmatched} unmatched, "
            f"{len(observed)} async sites, both reads verified"
        )


def check_core(data):
    """Use the pinned example's table declarations with a controlled blocking read."""
    declarations = [node for node in ast.parse(data).body if isinstance(node, ast.Assign)]
    assert [node.targets[0].id for node in declarations] == ["meta", "t1"]
    schema = "\n".join(ast.unparse(node) for node in declarations)
    source = (
        "from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, select\n"
        + schema
        + "\n\n"
        + """async def read(url):
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            result = conn.execute(select(t1).order_by(t1.c.id))
            return result.all()
    finally:
        engine.dispose()
"""
    )
    with cluster() as pg, tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "core.py"
        path.write_text(source)
        for variant in ("original", "patched"):
            url = seed(pg, variant)
            with connect(url) as conn:
                conn.execute("CREATE TABLE t1 AS SELECT * FROM items")
            with capture(directory) as log:
                rows = asyncio.run(runpy.run_path(str(path))["read"](url))
            assert rows == [(1, "Ada"), (2, "Lin")]
            report = plan(directory, log)
            assert not report.unmatched and not report.dropped
            (event,) = log.events
            if variant == "original":
                assert event.mode == "sync"
                assert apply(directory, report) == ("core.py",)
            else:
                assert event.mode == "async" and not report.edits
        print("Core sample adaptation passed both databases and the second plan was empty")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres", action="store_true", help="Exercise the adapted Core case")
    parser.add_argument("--native", action="store_true", help="Run the pinned async Core example")
    args = parser.parse_args()
    path = Path(__file__).parents[1] / "fixtures/public_sources.json"
    manifest = json.loads(path.read_text())
    assert manifest["version"] == 1
    for case in manifest["cases"]:
        data = subprocess.check_output(["curl", "-qfsSL", "--max-time", "30", case["source"]])
        name = case["name"]
        if digest(data) != case["sha256"]:
            raise ValueError(f"Upstream hash changed for {name}")
        sites = scan_source(f"{name}.py", data)
        assert len(sites) == case["candidate_count"], name
        assert len(recipes(data)) == case["eligible"], name
        if name in {"before", "after"}:
            handler = next(
                node
                for node in ast.parse(data).body
                if getattr(node, "name", None) == "create_folder"
            )
            assert isinstance(handler, ast.AsyncFunctionDef) == (name == "after")
            database = next(arg for arg in handler.args.args if arg.arg == "db")
            assert database.annotation.id == ("AsyncSession" if name == "after" else "Session")
        print(f"{name}: {len(sites)} candidates, {case['eligible']} eligible")
        if args.native and name == "core":
            check_native(data)
        if args.postgres and name == "core":
            check_core(data)


if __name__ == "__main__":
    main()
