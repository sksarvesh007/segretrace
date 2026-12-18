import asyncio
import cProfile
import runpy
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import aiosqlite
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from segretrace import capture, plan, read_trace, scan
from segretrace.connectors.workload import import_otlp


def test_trace_identity_privacy_and_errors(tmp_path):
    src = tmp_path / "app.py"
    src.write_text("""
from sqlalchemy import create_engine, text
def read():
    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        π = 1; conn.execute(text("select :n"), {"n": "secret-value"}); conn.execute(text("select :n"), {"n": 2})
        conn.execute(text("select 'secret-value' /* secret-value */"))
        conn.execute(text("select * from secret_table"))
""")
    fetch = runpy.run_path(str(src))["read"]
    with (
        capture(tmp_path, templates=True) as outer,
        capture(tmp_path, limit=2) as inner,
        pytest.raises(OperationalError),
    ):
        fetch()
    assert len(inner.events) == 2 and inner.dropped == 2
    assert len(outer.events) == 4 and not outer.dropped
    assert [s.id for s in outer.inventory.sites] == [e.site_id for e in outer.events]
    assert outer.events[-1].outcome == "error"
    assert outer.events[0].fingerprint == outer.events[1].fingerprint
    assert outer.events[2].template is None
    path = tmp_path / "trace.jsonl"
    outer.write(path)
    assert "secret" not in path.read_text()
    assert plan(tmp_path, path) == plan(tmp_path, outer)
    path.write_text(outer.events[0].json_line())
    with pytest.raises(ValueError, match="summary"):
        list(read_trace(path))


def test_async_greenlet_and_worker(tmp_path):
    src = tmp_path / "app.py"
    src.write_text("""
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
async def read():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.connect() as c:
        first = await (
            c.execute(text("select 1"))
        )
        second = await c.execute(text("select 1"))
        assert first.all() == second.all()
    await engine.dispose()
""")
    with cProfile.Profile(), capture(tmp_path) as log:
        asyncio.run(runpy.run_path(str(src))["read"]())
    assert [s.id for s in log.inventory.sites] == [e.site_id for e in log.events]
    assert all(e.mode == "async" and e.lane == "loop" for e in log.events)


def test_direct_adapters(tmp_path):
    src = tmp_path / "driver.py"
    src.write_text("""
def read(log, db):
    return log.driver(db).execute("select 1").fetchone()

async def read_async(log, db):
    cursor = await log.driver(db).execute("select 2")
    return await cursor.fetchone()
""")
    code = runpy.run_path(str(src))
    with capture(tmp_path) as log:
        sync = sqlite3.connect(":memory:")
        try:
            assert code["read"](log, sync) == (1,)
        finally:
            sync.close()

        async def query():
            async with aiosqlite.connect(":memory:") as db:
                assert await code["read_async"](log, db) == (2,)

        asyncio.run(query())
    assert [e.adapter for e in log.events] == ["sqlite3", "aiosqlite"]
    assert all(e.site_id for e in log.events)


def test_concurrent_detach(tmp_path):
    started = threading.Event()
    resume = threading.Event()

    def pause():
        started.set()
        resume.wait(timeout=5)

    def work():
        with create_engine("sqlite://").connect() as conn:
            return conn.execute(text("SELECT 1")).scalar_one()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with capture(tmp_path) as log:
            log.locator.current = pause
            result = pool.submit(work)
            assert started.wait(timeout=3)
        resume.set()
        assert result.result() == 1
    assert log.dropped == 1 and not log.events and not log._pending


def test_capture_repeated_and_batch(tmp_path):
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.exec_driver_sql("create table t(id integer)")
        for _ in range(2):
            with capture(tmp_path) as log:
                conn.execute(text("insert into t values (:n)"), [{"n": 1}, {"n": 2}])
            assert len(log.events) == 1 and log.events[0].many


def test_scan_invalid_and_stale(tmp_path):
    (tmp_path / "bad.py").write_text("def :")
    path = tmp_path / "old.py"
    path.write_text("def run(c): return c.execute('old')")
    stale = runpy.run_path(str(path))["run"]
    path.write_text("def run(c): return c.execute('new')")
    assert len(scan(tmp_path).diagnostics) == 1
    with capture(tmp_path) as log, create_engine("sqlite://").connect() as conn:

        class Wrapper:
            def execute(self, sql):
                return conn.execute(text("SELECT 1"))

        stale(Wrapper())
    assert log.events[0].site_id is None


def test_otlp():
    span = {
        "kind": 3,
        "attributes": [
            {"key": "db.system.name", "value": {"stringValue": "postgresql"}},
            {"key": "db.operation.name", "value": {"stringValue": "SELECT"}},
            {"key": "db.query.text", "value": {"stringValue": "secret"}},
        ],
    }
    (summary,) = import_otlp({"resourceSpans": [{"scopeSpans": [{"spans": [span, span]}]}]})
    assert summary.calls == 2 and "secret" not in summary.json_line()


def test_django_hook_preserves_params_and_exceptions(tmp_path):
    from types import SimpleNamespace

    # The optional public benchmark runs Django itself. Keep unit tests dependency-free.
    connection = SimpleNamespace(
        vendor="sqlite",
        Database=sqlite3,
        execute_wrapper=lambda hook: hook,
    )
    params = [("sensitive",)]
    context = {"connection": connection}

    def execute(sql, values, many, ctx):
        assert values is params and ctx is context
        if many:
            return params
        raise RuntimeError("db error")

    with capture(tmp_path) as log:
        wrapper = log.django(connection)
        assert wrapper(execute, "INSERT into tbl values (?)", params, True, context) is params
        with pytest.raises(RuntimeError, match="db error"):
            wrapper(execute, "SELECT ?", params, False, context)
    a, b = log.events
    assert a.adapter == "django" and a.backend == "sqlite" and a.driver == "sqlite3"
    assert a.many and a.outcome == "ok" and b.outcome == "error"
    assert "sensitive" not in a.json_line() and "db error" not in b.json_line()
    assert not plan(tmp_path, log).edits
