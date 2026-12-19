import asyncio
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import ProgrammingError

from segretrace import Plan, Scenario, apply, capture, origin, plan, read_trace, stress
from segretrace.connectors.workload import delta, snapshot
from tests.lab import binaries, cluster, connect, seed

EXAMPLE = Path(__file__).parents[2] / "examples/mixed.py"


@pytest.fixture(scope="module")
def database():
    try:
        binaries()
    except FileNotFoundError as error:
        pytest.skip(str(error))
    with cluster() as url:
        yield url


def test_aggregate_and_direct_driver(database, tmp_path):
    url = seed(database, "counters")
    script = tmp_path / "driver.py"
    script.write_text(
        'def run(log, conn):\n    return log.driver(conn).execute("SELECT * FROM items").fetchall()\n'
    )
    query = runpy.run_path(str(script))["run"]
    with connect(url) as conn:
        before = snapshot(conn, "lab")
        with capture(tmp_path) as log:
            for _ in range(3):
                assert len(query(log, conn)) == 2
        after = snapshot(conn, "lab")
    assert any(item.calls == 3 for item in delta(before, after))
    assert all(e.adapter == "psycopg" and e.site_id for e in log.events)
    assert len(log.events) == 3 and "items" not in after.json_line()
    with pytest.raises(ValueError):
        delta(before, after.model_copy(update={"reset": "changed"}))


def test_cli_pipeline(database, tmp_path):
    app = tmp_path / "mixed.py"
    shutil.copy(EXAMPLE, app)
    initial = app.read_bytes()
    source, migrated = seed(database, "baseline"), seed(database, "candidate")

    def cli(*args, target=source):
        env = dict(os.environ, SEGRETRACE_LAB_URL=target.render_as_string(hide_password=False))
        return subprocess.run(
            [sys.executable, "-m", "segretrace", *args],
            cwd=tmp_path,
            env=env,
            check=True,
            text=True,
            capture_output=True,
        ).stdout

    assert "4 candidate" in cli("scan")
    cli("trace", "--templates", "-o", "a.jsonl", "--", "mixed.py")
    assert source.password not in (tmp_path / "a.jsonl").read_text()
    output = cli("plan", "a.jsonl", "-o", "a.plan")
    assert "await conn.execute" in output
    assert initial == app.read_bytes()
    proposal = Plan.model_validate_json((tmp_path / "a.plan").read_bytes())
    expected = Path(__file__).parents[1] / "fixtures/mixed.diff"
    assert proposal.diff == expected.read_text()
    assert not proposal.unmatched and not proposal.dropped
    assert {f.site.function: f.reason for f in proposal.findings} == {
        "inline": "eligible",
        "native": "already_async",
        "worker": "off_loop",
        "unused": "unobserved",
    }
    assert proposal == plan(tmp_path, reversed(list(read_trace(tmp_path / "a.jsonl"))))
    assert "Updated 1" in cli("apply", "a.plan")
    with pytest.raises(ValueError, match="Stale"):
        apply(tmp_path, proposal)
    cli("trace", "--templates", "-o", "b.jsonl", "--", "mixed.py", target=migrated)
    assert not plan(tmp_path, tmp_path / "b.jsonl").edits
    events = [list(read_trace(tmp_path / filename))[:-1] for filename in ("a.jsonl", "b.jsonl")]
    assert [e.mode for e in events[1]] == ["async", "sync", "async"]
    assert [e.lane for e in events[0]] == ["loop", "worker", "loop"]
    assert [e.fingerprint for e in events[0]] == [e.fingerprint for e in events[1]]
    assert all(e.site_id and e.fingerprint for run in events for e in run)
    for url in (source, migrated):
        with connect(url) as conn:
            assert conn.execute("SELECT * FROM items ORDER BY id").fetchall() == [
                (1, "Ada"),
                (2, "Lin"),
            ]
            assert conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                "AND pid <> pg_backend_pid()"
            ).fetchone() == (0,)


def test_http_and_cancellation(database, tmp_path):
    app = tmp_path / "api.py"
    shutil.copy(EXAMPLE, app)
    before = seed(database, "http_before")
    after = seed(database, "http_after")

    async def request(url):
        api = FastAPI()
        inline = runpy.run_path(str(app))["inline"]

        @api.get("/items")
        async def items():
            with origin("GET /items"):
                return [list(row) for row in await inline(url)]

        async with AsyncClient(transport=ASGITransport(app=api), base_url="http://test") as client:
            response = await client.get("/items")
            return response.status_code, response.json()

    with capture(tmp_path) as log:
        baseline = asyncio.run(request(before))
    assert log.events[0].origin == "GET /items"
    assert apply(tmp_path, plan(tmp_path, log)) == ("api.py",)
    assert asyncio.run(request(after)) == baseline == (200, [[1, "Ada"], [2, "Lin"]])

    async def cancellation():
        with connect(after) as lock:
            lock.execute("LOCK TABLE items IN ACCESS EXCLUSIVE MODE")
            task = asyncio.create_task(request(after))
            for _ in range(100):
                await asyncio.sleep(0.01)
                lock.execute("SELECT pg_stat_clear_snapshot()")
                if lock.execute(
                    "SELECT count(*) FROM pg_stat_activity WHERE "
                    "datname=current_database() AND wait_event_type='Lock'"
                ).fetchone()[0]:
                    break
            else:
                pytest.fail("The candidate never reached the lock wait")
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)
        assert await request(after) == baseline

    with capture(tmp_path) as cancelled:
        asyncio.run(cancellation())
    assert [e.outcome for e in cancelled.events] == ["cancelled", "ok"]
    for target in (before, after):
        with connect(target) as conn:
            conn.execute("DROP TABLE items")
        if target == before:
            app.write_bytes(EXAMPLE.read_bytes())
        else:
            apply(tmp_path, plan(tmp_path, log))
        with capture(tmp_path) as failed, pytest.raises(ProgrammingError) as raised:
            asyncio.run(request(target))
        assert raised.value.orig.sqlstate == "42P01"
        assert failed.events[0].outcome == "error"


def test_stress_review_apply_and_retest(database, tmp_path):
    app = tmp_path / "queries.py"
    shutil.copy(EXAMPLE, app)
    url = seed(database, "stress")
    trace = tmp_path / "stress.jsonl"

    def measure(output=None):
        inline = runpy.run_path(str(app))["inline"]

        async def request():
            rows = [list(row) for row in await inline(url)]
            assert rows == [[1, "Ada"], [2, "Lin"]]
            return rows

        return asyncio.run(
            stress(
                tmp_path,
                {"GET /items": Scenario(request, max_sql=1)},
                requests=6,
                concurrency=2,
                output=output,
            )
        )

    original = app.read_bytes()
    before = measure(trace)
    assert before.recorded == before.paths[0].sync_on_loop == 6
    assert not before.passed and before.eligible_edits == 1
    assert before.paths[0].observations[0].migration == "eligible"
    assert app.read_bytes() == original and url.password not in trace.read_text()
    proposal = plan(tmp_path, trace)
    assert "await conn.execute" in proposal.diff
    assert apply(tmp_path, proposal) == ("queries.py",)
    after = measure()
    assert after.passed and after.recorded == 6
    assert after.paths[0].observations[0].migration == "already_async"
    assert after.eligible_edits == after.paths[0].sync_on_loop == 0
