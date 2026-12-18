import asyncio
import json
import runpy

import pytest
from sqlalchemy import Column, Integer, create_engine
from sqlalchemy.orm import Session, declarative_base

from segretrace import audit, capture, plan, scan
from segretrace.cli import main
from segretrace.models import Summary


def test_legacy_query_on_loop_is_reported_but_never_rewritten(tmp_path, capsys):
    source = tmp_path / "folders.py"
    source.write_text(
        "def load(db, model):\n"
        "    return [x.id for x in db.query(model).filter_by(id=1).all()]\n"
        "async def route(db, model):\n"
        "    return load(db, model)\n"
    )
    route = runpy.run_path(str(source))["route"]
    base = declarative_base()

    class Folder(base):
        __tablename__ = "folders"
        id = Column(Integer, primary_key=True)

    engine = create_engine("sqlite://")
    base.metadata.create_all(engine)
    trace = tmp_path / "trace.jsonl"
    with Session(engine) as db:
        db.add(Folder(id=1))
        db.commit()
        with capture(tmp_path, output=trace) as log:
            assert asyncio.run(route(db, Folder)) == [1]
    engine.dispose()
    report = audit(tmp_path, log, slow_ms=60_000)
    assert report.executions == 1 and not report.unmatched and not report.dropped
    (issue,) = report.issues
    assert issue.category == "sync_on_loop"
    assert (issue.site.function, issue.site.method, issue.site.span[0]) == ("load", "all", 2)
    assert not plan(tmp_path, trace).edits
    assert main(["audit", str(trace), "--root", str(tmp_path), "--json", "--slow-ms", "60000"]) == 0
    assert json.loads(capsys.readouterr().out) == report.model_dump(mode="json")
    source.write_text("# changed\n" + source.read_text())
    stale = audit(tmp_path, trace, slow_ms=60_000)
    assert stale.unmatched == 1 and stale.issues[0].site is None


def test_audit_preserves_unmatched_evidence_without_claiming_a_source(tmp_path):
    with capture(tmp_path, limit=1) as log:
        with pytest.raises(RuntimeError), log.observe("sqlite3", "SELECT 1"):
            raise RuntimeError("private")
        with log.observe("sqlite3", "SELECT 2"):
            pass
    event = log.events[0].model_copy(update={"duration_ns": 10_000_000})
    assert audit(tmp_path, log).dropped == 1
    records = [
        event,
        event.model_copy(update={"lane": "loop", "mode": "async", "outcome": "ok"}),
        event.model_copy(update={"lane": "worker", "outcome": "incomplete", "duration_ns": 1}),
        Summary(recorded=3, dropped=1),
    ]
    report = audit(tmp_path, records, slow_ms=10)
    assert report.executions == report.unmatched == 3 and report.dropped == 1
    assert {i.category: i.occurrences for i in report.issues} == {
        "execution_error": 1,
        "slow_execution": 2,
        "incomplete": 1,
    }
    assert "private" not in report.json_line()


def test_terminal_methods_require_a_recognizable_query_chain(tmp_path):
    (tmp_path / "example.py").write_text(
        "db.query(M).filter_by(id=1).first()\n"
        "session.query(M).order_by(M.id).limit(10).all()\n"
        "items.count(2)\nother.query(M).all()\ndb.query(M).custom().all()\n"
    )
    assert [
        (site.method, site.span[0]) for site in scan(tmp_path).sites if site.method != "query"
    ] == [("first", 1), ("all", 2)]


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_invalid_threshold(tmp_path, value):
    with pytest.raises(ValueError):
        audit(tmp_path, [], slow_ms=value)


def test_ci_gate_is_opt_in_and_preserves_json(tmp_path, capsys):
    trace = tmp_path / "trace.jsonl"
    with capture(tmp_path, output=trace, limit=1) as log:
        for _ in range(2):
            with log.observe("sqlite3", "select 1"):
                pass
    args = ["audit", str(trace), "--root", str(tmp_path), "--json"]
    assert main(args) == 0
    original = capsys.readouterr().out
    assert main(args + ["--fail-on", "empty"]) == 0
    capsys.readouterr()
    assert main(args + ["--fail-on", "unmatched", "--fail-on", "dropped"]) == 1
    output = capsys.readouterr()
    assert output.out == original
    assert "Audit failed on dropped, unmatched" in output.err
    assert json.loads(output.out)["executions"] == 1


def test_ci_gate_flags_empty_traces_and_scanner_diagnostics(tmp_path, capsys):
    (tmp_path / "broken.py").write_text("def (")
    trace = tmp_path / "trace.jsonl"
    with capture(tmp_path, output=trace):
        pass
    assert audit(tmp_path, trace).signals == {"empty", "diagnostics"}
    args = ["audit", str(trace), "--root", str(tmp_path)]
    assert main(args + ["--fail-on", "empty"]) == 1
    assert main(args + ["--fail-on", "diagnostics"]) == 1
    with pytest.raises(SystemExit) as invalid:
        main(args + ["--fail-on", "not-a-signal"])
    assert invalid.value.code == 2
