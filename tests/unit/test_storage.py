import runpy
from concurrent.futures import ThreadPoolExecutor

import pytest

from segretrace import capture, plan, read_shards, read_trace
from segretrace.tracing.storage import TraceWriter


def test_shards(tmp_path):
    script = tmp_path / "client.py"
    script.write_text("""
import sqlite3
def run(log):
    connection = sqlite3.connect(":memory:")
    try:
        return log.driver(connection).execute("select 1").fetchone()
    finally:
        connection.close()
""")
    query = runpy.run_path(str(script))["run"]
    paths = [tmp_path / f"{index}.jsonl" for index in range(3)]
    for path in paths:
        with capture(tmp_path, output=path) as log, ThreadPoolExecutor(4) as pool:
            assert list(pool.map(query, [log] * 50)) == [(1,)] * 50
        assert path.stat().st_mode & 0o077 == 0
        assert plan(tmp_path, log).findings[0].observations == 50
    proposal = plan(tmp_path, read_shards(paths))
    assert proposal.findings[0].observations == 150
    assert proposal == plan(tmp_path, read_shards(reversed(paths)))
    with pytest.raises(ValueError, match="Duplicate"):
        list(read_shards(paths * 2))
    with pytest.raises(FileExistsError), capture(tmp_path, output=paths[0]):
        pass


def test_pressure_is_visible(tmp_path, monkeypatch):
    path = tmp_path / "pressure.jsonl"
    monkeypatch.setattr(TraceWriter, "offer", lambda *_: False)
    with capture(tmp_path, output=path) as log, log.observe("sqlite3", "select 1"):
        pass
    assert log.recorded == 0 and log.dropped == 1
    assert plan(tmp_path, path).dropped == 1


def test_missing_summary_and_invalid_records(tmp_path):
    path = tmp_path / "invalid.jsonl"
    for content in ("", "x" * 65537, '{"version":2,"kind":"summary","recorded":0,"dropped":0}'):
        path.write_text(content)
        with pytest.raises(ValueError):
            list(read_trace(path))
