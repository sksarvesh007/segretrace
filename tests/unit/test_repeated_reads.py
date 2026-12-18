import asyncio
import json
import runpy
import sqlite3
from contextlib import closing

import pytest

from segretrace import audit, capture, origin, plan, read_trace, scan
from segretrace.cli import main
from segretrace.models import Execution, Summary


@pytest.fixture
def read_event(tmp_path):
    source = tmp_path / "query.py"
    source.write_text("def fetch(c): return c.execute('select 1')")
    (site,) = scan(tmp_path).sites
    return Execution(
        invocation="1",
        site_id=site.id,
        origin="request",
        scope_id="a" * 32,
        adapter="sqlite3",
        driver="sqlite3",
        backend="sqlite",
        mode="sync",
        lane="sync",
        operation="SELECT",
        duration_ns=12,
        outcome="ok",
    )


def test_scoped_reads_reach_cli_and_preserve_privacy(tmp_path, read_event, capsys):
    path = tmp_path / "events.jsonl"
    fetch = runpy.run_path(str(tmp_path / "query.py"))["fetch"]
    with closing(sqlite3.connect(":memory:")) as conn, capture(tmp_path, output=path) as log:
        for count in (2, 2, 3, 7):
            with origin("GET /items"):
                for _ in range(count):
                    assert fetch(log.driver(conn)).fetchone() == (1,)
    records = list(read_trace(path))[:-1]
    assert len({r.scope_id for r in records}) == 4
    assert all(r.origin == "GET /items" and r.site_id == read_event.site_id for r in records)
    assert "select 1" not in path.read_text()
    report = audit(tmp_path, log, repeat_threshold=3)
    (issue,) = report.issues
    assert (issue.category, issue.occurrences, issue.max_reads_per_scope) == (
        "repeated_read",
        10,
        7,
    )
    assert not plan(tmp_path, path).edits
    args = ["audit", str(path), "--root", str(tmp_path), "--repeat-threshold", "3"]
    assert main(args + ["--json"]) == 0
    assert json.loads(capsys.readouterr().out) == report.model_dump(mode="json")
    assert main(args) == 0
    assert "peak_reads=7" in capsys.readouterr().out
    assert main(args + ["--fail-on", "repeated_read"]) == 1


def test_interleaving_and_first_duration(tmp_path, read_event):
    other = read_event.model_copy(update={"scope_id": "b" * 32})
    slowest = read_event.model_copy(update={"duration_ns": 75})
    (issue,) = audit(
        tmp_path, [slowest, other, read_event, other, read_event], repeat_threshold=3
    ).issues
    assert issue.max_duration_ns == 75 and issue.occurrences == 3
    report = audit(tmp_path, [read_event, other, read_event], repeat_threshold=2, max_groups=1)
    assert not report.issues
    assert "group limit" in report.diagnostics[0]


def test_no_correlation_across_shards_or_ineligible_reads(tmp_path, read_event):
    summary = Summary(recorded=1, dropped=0)
    rows = [read_event, summary, read_event]
    for update in [
        {"driver": "other"},
        {"backend": "other"},
        {"adapter": "sqlalchemy"},
        {"origin": "request", "scope_id": None},
        {"many": True},
        {"operation": "UPDATE"},
        {"outcome": "error"},
        {"outcome": "cancelled"},
        {"site_id": "stale"},
    ]:
        rows.append(read_event.model_copy(update=update))
    rows.extend([read_event.model_copy(update={"scope_id": None})] * 4)
    report = audit(tmp_path, rows, repeat_threshold=2)
    assert report.unmatched == 1
    assert [i.category for i in report.issues] == ["execution_error"]


def test_scopes_are_task_local_and_restore_parent(tmp_path):
    async def task():
        with origin("job"):
            await asyncio.sleep(0)
            with log.observe("sqlite3", "select 1"):
                pass

    async def run():
        with origin("outer"):
            with log.observe("sqlite3", "select 1"):
                pass
            await asyncio.gather(*(task() for _ in range(50)))
            with log.observe("sqlite3", "select 1"):
                pass
        with log.observe("sqlite3", "select 1"):
            pass

    with capture(tmp_path) as log:
        asyncio.run(run())
    assert log.events[0].scope_id == log.events[-2].scope_id
    assert len({e.scope_id for e in log.events[:-1]}) == 51
    assert log.events[-1].scope_id is None


@pytest.mark.parametrize(
    "args",
    [{"repeat_threshold": 1}, {"repeat_threshold": 2.1}, {"max_groups": 0}, {"max_groups": True}],
)
def test_invalid_group_limits(tmp_path, args):
    with pytest.raises(ValueError):
        audit(tmp_path, [], **args)
