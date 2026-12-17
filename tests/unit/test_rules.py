import os

import pytest

from benchmarks.corpus import BODY, HEADER, source_run, synthetic_event
from segretrace import apply, plan, scan
from segretrace.analysis.rewrite import recipes, render
from segretrace.analysis.scan import scan_source
from segretrace.models import Summary

SOURCE = HEADER + BODY.format(key="items")


@pytest.mark.parametrize(
    "original,replacement",
    [
        ("async def", "def"),
        ("async def", "@decorator\nasync def"),
        ("create_engine(url)", "wrap(create_engine(url))"),
        ("create_engine(url)", "create_engine('sqlite://')"),
        ("create_engine(url)", "create_engine(make_url())"),
        ("create_engine(url)", "create_engine(url, pool_size=10)"),
        ("create_engine(url)", "create_engine(**options)"),
        ("create_engine(url)", "create_engine(*urls)"),
        ("create_engine(url)", "other.create_engine(url)"),
        ("read_items(url)", "read_items(url, select)"),
        ("read_items(url)", "read_items(url, create_engine)"),
        ("read_items(url)", "read_items(url, items)"),
        ("read_items(url)", "read_items(url, **kwargs)"),
        ("    try:", "    register(engine)\n    try:"),
        ("engine.connect()", "engine.begin()"),
        ("engine.connect()", "engine.connect().execution_options(stream_results=True)"),
        ("as connection:", "as connection, another():"),
        ("as connection:", "as engine:"),
        ("result =", "connection ="),
        ("result =", "engine ="),
        ("result =", "register(connection)\n            result ="),
        ("connection.execute", "connection.exec_driver_sql"),
        ("connection.execute", "connection.stream"),
        ("connection.execute", "other.execute"),
        ("select(items)", "text('SELECT * FROM items')"),
        ("select(items)", "select(*columns)"),
        ("select(items)", "select(func.nextval('seq'))"),
        ("select(items)", "select(items).with_for_update()"),
        ("select(items)", "select(items).execution_options(stream_results=True)"),
        ("select(items)", "select(items).order_by(other.c.id)"),
        ("select(items)", "select(items).order_by(items.c.missing)"),
        ("select(items)", "select(items).where(items.c.id > 1)"),
        ("select(items)", "select(items), params"),
        ("select(items)", "delete(items)"),
        ("select(items)", "select(missing)"),
        ("return result.all()", "return result"),
        ("return result.all()", "return result.first()"),
        ("return result.all()", "return result.scalars().all()"),
        ("return result.all()", "yield result.all()"),
        ("    finally:", "    except Exception:\n        raise\n    finally:"),
        ("engine.dispose()", "engine.dispose(close=False)"),
        ("engine.dispose()", "other.dispose()"),
        ("engine.dispose()", "engine.dispose()\n        extra()"),
        ("Integer, primary_key", "custom_type, primary_key"),
        ("MetaData()", "make_metadata()"),
        ("from sqlalchemy", "from local"),
        ("from sqlalchemy", "from .sqlalchemy"),
        ("items = Table", "from other import *\nitems = Table"),
        ("items = Table", "if flag:\n    from other import *\nitems = Table"),
        ("items = Table", "def fn(x=(create_engine := custom)):\n    pass\nitems = Table"),
        ("items = Table", "match custom:\n    case create_engine: pass\nitems = Table"),
        ("items = Table", "if flag:\n    create_engine = custom\nitems = Table"),
        ("items = Table", "def mutate():\n    global select\n    select = custom\nitems = Table"),
        ("items = Table", "items = user_table\nitems = Table"),
    ],
)
def test_abstain(original, replacement):
    assert original in SOURCE
    assert not recipes(SOURCE.replace(original, replacement).encode())


@pytest.mark.parametrize(
    "source",
    [
        SOURCE,
        SOURCE.rstrip(),
        SOURCE.replace("\n", "\r\n"),
        SOURCE.replace("connection", "接続"),
        SOURCE.replace("create_engine(url)", "(create_engine  # preserve\n    )(url)"),
        SOURCE.replace(
            "select(items)", "select(\n                items  # preserve\n            )"
        ),
        SOURCE.replace("create_engine,", "create_engine as factory,").replace(
            "create_engine(url)", "factory(url)"
        ),
        SOURCE.replace("read_items(url)", "read_items(url, _ｓegretrace_async_engine)"),
    ],
)
def test_convert(source):
    data = source.encode()
    (recipe,) = recipes(data).values()
    result = render(data, [recipe])
    assert not recipes(result)
    assert result.count(b"await ") == 2 and b"async with engine.connect()" in result
    assert result.count(b"# preserve") == data.count(b"# preserve")
    assert result.endswith(b"\n") == data.endswith(b"\n")
    assert b"return result.all()" in result


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"mode": "async"}, "conflicting_evidence"),
        ({"lane": "worker"}, "mixed_execution_contexts"),
        ({"driver": "psycopg2"}, "unsupported_execution"),
        ({"operation": "DELETE"}, "unsupported_execution"),
        ({"many": True}, "unsupported_execution"),
        ({"outcome": "error"}, "failed_execution"),
        ({"outcome": "cancelled"}, "failed_execution"),
    ],
)
def test_conflicts(tmp_path, changes, reason):
    (tmp_path / "app.py").write_text(SOURCE)
    (site,) = scan(tmp_path).sites
    evidence = [synthetic_event(site), synthetic_event(site, **changes)]
    report = plan(tmp_path, evidence)
    assert report.json_line() == plan(tmp_path, reversed(evidence)).json_line()
    assert report.findings[0].reason == reason and not report.edits


def test_stale_and_dropped(tmp_path):
    path = tmp_path / "app.py"
    path.write_text(SOURCE)
    (site,) = scan(tmp_path).sites
    evidence = [synthetic_event(site)]
    assert not plan(tmp_path, [*evidence, Summary(dropped=1, recorded=1)]).edits
    path.write_text("# changed\n" + SOURCE)
    report = plan(tmp_path, evidence)
    assert report.unmatched == 1 and not report.edits


def test_preflight_and_rollback(tmp_path, monkeypatch):
    for name in ("a.py", "b.py"):
        (tmp_path / name).write_text(SOURCE)
    proposal = plan(tmp_path, [synthetic_event(site) for site in scan(tmp_path).sites])
    first, second = proposal.edits
    for changes in ({"path": "../a.py"}, {"diff": "invalid"}, {"sites": ()}):
        corrupt = proposal.model_copy(update={"edits": (first.model_copy(update=changes), second)})
        with pytest.raises(ValueError):
            apply(tmp_path, corrupt)
    with pytest.raises(ValueError):
        apply(tmp_path, proposal.model_copy(update={"findings": ()}))
    with pytest.raises(ValueError):
        apply(tmp_path, proposal.model_copy(update={"edits": (first, first, second)}))
    replace = os.replace

    def interrupted(src, dst):
        if dst.name == "b.py":
            raise OSError("simulated failure")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", interrupted)
    with pytest.raises(OSError, match="simulated"):
        apply(tmp_path, proposal)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.py", "b.py"]
    assert all(path.read_text() == SOURCE for path in tmp_path.iterdir())


def test_seeded_shards():
    assert source_run(1000, 42, 2) == source_run(1000, 42, 1)


def test_scopes():
    data = b"""
import sqlite3 as s
import aiosqlite
c = s.connect(':memory:')
def fun(x=c.execute('a')):
    return (lambda c: c.execute('b'))(x)
[c.execute('c') for c in mixed]
c.execute('d')
if flag:
    c = aiosqlite.connect(path)
c.execute('e')
"""
    assert [s.mode for s in scan_source("app.py", data)] == [
        "sync",
        "unknown",
        "unknown",
        "sync",
        "unknown",
    ]
