import json

import pytest

from segretrace import capture, read_trace
from segretrace.models import Summary
from segretrace.tracing.storage import TraceWriter


@pytest.mark.parametrize("missing", ["kind", "version"])
@pytest.mark.parametrize("row", [0, 1])
def test_missing_discriminators(tmp_path, missing, row):
    path = tmp_path / "trace"
    with capture(tmp_path, output=path) as log, log.observe("sqlite3", "select 1"):
        pass
    records = list(map(json.loads, path.read_text().splitlines()))
    assert "scope_id" not in records[0]
    event, summary = read_trace(path)
    assert event.scope_id is None and summary.recorded == 1
    records[row].pop(missing)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    with pytest.raises(ValueError):
        list(read_trace(path))


def test_writer_refuses_records_after_close(tmp_path):
    writer = TraceWriter(tmp_path / "trace", 1)
    writer.close(Summary(recorded=0, dropped=0))
    assert not writer.offer(None)


def test_close_does_not_hide_application_failure(tmp_path, monkeypatch):
    def fail(self, summary):
        close(self, summary)
        raise OSError("private data")

    close = TraceWriter.close
    monkeypatch.setattr(TraceWriter, "close", fail)
    with (
        pytest.raises(RuntimeError, match="original") as caught,
        capture(tmp_path, output=tmp_path / "trace"),
    ):
        raise RuntimeError("original")
    assert "OSError" in caught.value.__notes__[0]
    assert "private data" not in str(caught.value.__notes__)
    with pytest.raises(OSError), capture(tmp_path, output=tmp_path / "other"):
        pass


def test_worker_failure_is_visible_and_trace_cannot_be_replayed(tmp_path, monkeypatch):
    from segretrace.tracing import storage

    def broken(_):
        raise OSError("disk full")

    path = tmp_path / "trace"
    monkeypatch.setattr(storage, "encode", broken)
    with (
        pytest.raises(OSError, match="disk full"),
        capture(tmp_path, output=path, queue_size=1) as log,
    ):
        with log.observe("sqlite3", "select 1"):
            pass
        log.writer.worker.join(timeout=5)
        assert not log.writer.worker.is_alive()
        with log.observe("sqlite3", "select 2"):
            pass
        assert log.dropped == 1
    with pytest.raises(ValueError, match="summary"):
        list(read_trace(path))
