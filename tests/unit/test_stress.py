import asyncio
import json
import runpy
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from segretrace import Execution, Scenario, StressReport, read_trace, stress
from segretrace.cli import main
from segretrace.stress import _loaded

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def test_demo_mixed_contexts_and_cli(tmp_path, capsys):
    trace = tmp_path / "trace.jsonl"
    args = [
        "stress",
        "--suite",
        str(EXAMPLES / "stress_demo.py"),
        "--root",
        str(EXAMPLES),
        "--requests",
        "11",
        "--concurrency",
        "3",
        "--json",
        "-o",
        str(trace),
    ]
    assert main(args) == 1
    captured = capsys.readouterr()
    assert not captured.err
    report = StressReport.model_validate_json(captured.out)
    assert not report.passed and report.recorded == 11
    assert report.dropped == report.unmatched == report.unattributed == report.eligible_edits == 0
    assert [path.requests for path in report.paths] == [4, 4, 3]
    assert [path.sync_on_loop for path in report.paths] == [4, 0, 0]
    inline, worker, native = [path.observations[0] for path in report.paths]
    assert inline.site == worker.site
    assert inline.migration == worker.migration == "mixed_execution_contexts"
    assert (worker.mode, worker.lane) == ("sync", "worker")
    assert (native.mode, native.lane) == ("async", "loop")
    records = [entry for entry in read_trace(trace) if isinstance(entry, Execution)]
    assert len({entry.scope_id for entry in records}) == 11
    assert all(entry.scope_id and not entry.template for entry in records)
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code == 2


def test_orm_budget_multiline_attribution_and_same_site_different_routes(tmp_path):
    source = tmp_path / "repo.py"
    source.write_text("""
import asyncio
from sqlalchemy import Integer, Column, create_engine
from sqlalchemy.orm import DeclarativeBase, Session
class Base(DeclarativeBase):
    pass
class Item(Base):
    __tablename__ = "items"
    id = Column(Integer, primary_key=True)

def fetch(n):
    with Session(engine) as session:
        for _ in range(n):
            items = (
                session.query(Item)
                .order_by(Item.id)
                .all()
            )
        return [i.id for i in items]
async def query(n):
    return await asyncio.to_thread(fetch, n)
engine = create_engine("sqlite:///" + __file__ + ".db")
Base.metadata.create_all(engine)
with Session(engine) as session:
    session.add_all([Item(id=1), Item(id=2)])
    session.commit()
""")
    app = runpy.run_path(str(source))
    cases = {
        "list": Scenario(lambda: app["query"](1), max_sql=1, max_orm_loads=2),
        "repeated": Scenario(lambda: app["query"](5), max_sql=1, max_orm_loads=1),
    }
    try:
        report = asyncio.run(stress(tmp_path, cases, requests=8, concurrency=3))
    finally:
        app["engine"].dispose()
    clean, repeated = report.paths
    assert not report.passed and not report.unmatched and not report.dropped
    assert report.signals["repeated_read"] == 20
    assert clean.peak_sql == 1 and clean.peak_orm_loads == 2 and not clean.suggestions
    assert repeated.peak_sql == 5 and repeated.peak_orm_loads == 2
    assert len(repeated.suggestions) == 3
    site = repeated.observations[0].site
    assert site.method == "all" and site.function == "fetch"
    assert site.span[0] < site.span[2]


def test_no_evidence_requires_explicit_zero_budget(tmp_path, capsys):
    script = tmp_path / "suite.py"
    script.write_text("""
from contextlib import asynccontextmanager
from segretrace import Scenario
async def empty():
    return {"private": "data"}
@asynccontextmanager
async def suite():
    yield {"empty": Scenario(empty, max_sql=0)}
""")
    args = ["stress", "--root", str(tmp_path), "--suite", str(script)]
    assert main(args) == 0
    assert "PASS" in capsys.readouterr().out
    script.write_text(script.read_text().replace(", max_sql=0", ""))
    assert main([*args, "--json"]) == 1
    data = capsys.readouterr().out
    assert "private" not in data and json.loads(data)["paths"][0]["suggestions"]


def test_response_drift_aborts_without_exposing_payload_or_leaking_listener(tmp_path, capsys):
    script = tmp_path / "unstable.py"
    script.write_text("""
from contextlib import asynccontextmanager
from segretrace import Scenario
values = iter(["stable", "stable", "sensitive"])
async def unstable():
    return next(values)
@asynccontextmanager
async def suite():
    yield {"drift": Scenario(unstable)}
""")
    with pytest.raises(SystemExit) as exc:
        main(
            [
                "stress",
                "--root",
                str(tmp_path),
                "--suite",
                str(script),
                "--requests",
                "1",
                "--concurrency",
                "1",
            ]
        )
    assert exc.value.code == 2
    assert "sensitive" not in capsys.readouterr().err
    assert not event.contains(Session, "loaded_as_persistent", _loaded)


@pytest.mark.parametrize("count,workers", [(0, 1), (1, 2), (2, 0), (100001, 1), (513, 513)])
def test_work_bounds_checked_before_scenarios(tmp_path, count, workers):
    with pytest.raises(ValueError):
        asyncio.run(
            stress(
                tmp_path,
                {"test": Scenario(lambda: pytest.fail())},
                requests=count,
                concurrency=workers,
            )
        )
    with pytest.raises(ValueError):
        Scenario(lambda: None, max_orm_loads=-1)
