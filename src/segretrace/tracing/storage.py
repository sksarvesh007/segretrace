"""Single-producer interface, bounded background JSON Lines writer and streaming reader."""

import os
from pathlib import Path
from threading import Condition, Thread
from typing import Annotated

from pydantic import Field, TypeAdapter

from ..models import Execution, Summary

_RECORD = TypeAdapter(Annotated[Execution | Summary, Field(discriminator="kind")])
_EXECUTION = TypeAdapter(Execution)
_SUMMARY = TypeAdapter(Summary)


def encode(record):
    if isinstance(record, Summary):
        return _SUMMARY.dump_json(record) + b"\n"
    # Drop optional null fields, keeping the required site_id even when unmatched.
    if record.site_id is not None:
        return _EXECUTION.dump_json(record, exclude_none=True) + b"\n"
    if record.scope_id is None:
        return _EXECUTION.dump_json(record, exclude={"scope_id"}) + b"\n"
    return _EXECUTION.dump_json(record) + b"\n"


def exclusive(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    return os.fdopen(fd, "wb", buffering=128 * 1024)


class TraceWriter:
    def __init__(self, path, capacity):
        if capacity < 1:
            raise ValueError("Queue capacity must be positive")
        self.path = Path(path).absolute()
        self.capacity = capacity
        self.batch_size = min(32, max(1, capacity // 4))
        self.pending = []
        self.condition = Condition()
        self.closing = False
        self.stream = exclusive(self.path)
        self.error = None
        self.worker = Thread(target=self._run, name="segretrace-writer", daemon=True)
        self.worker.start()

    def _run(self):
        while True:
            with self.condition:
                self.condition.wait_for(
                    lambda: self.closing or len(self.pending) >= self.batch_size
                )
                if not self.pending:
                    return
                batch, self.pending = self.pending, []
            # Propagate worker failures to close() even for unexpected encoder errors.
            try:
                self.stream.write(b"".join(map(encode, batch)))
            except Exception as error:  # noqa: BLE001
                with self.condition:
                    self.error = error
                return

    def offer(self, event):
        with self.condition:
            if self.closing or self.error is not None or len(self.pending) >= self.capacity:
                return False
            self.pending.append(event)
            if len(self.pending) == self.batch_size:
                self.condition.notify()
            return True

    def close(self, summary):
        with self.stream:
            with self.condition:
                self.closing = True
                self.condition.notify()
            self.worker.join()
            if self.error:
                raise self.error
            self.stream.write(encode(summary))


def read_trace(path: str | Path):
    """Read one complete capture, rejecting torn files and unrecognized fields."""
    with Path(path).open("rb") as stream:
        count = 0
        summary = None
        while line := stream.readline(65537):
            if len(line) > 65536:
                raise ValueError("Oversize trace record")
            if summary is not None:
                raise ValueError("Unexpected record after trace summary")
            record = _RECORD.validate_json(line)
            if "version" not in record.model_fields_set:
                raise ValueError("Missing trace record version")
            if isinstance(record, Summary):
                summary = record
            else:
                yield record
                count += 1
        if summary is None or count != summary.recorded:
            raise ValueError("Missing or inconsistent trace summary")
        yield summary


def read_shards(paths):
    """Accumulate evidence across workers without loading the traces into memory."""
    seen = set()
    for path in paths:
        info = Path(path).stat()
        identity = info.st_dev, info.st_ino
        if identity in seen:
            raise ValueError("Duplicate trace file")
        seen.add(identity)
        yield from read_trace(path)
