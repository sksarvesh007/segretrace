"""Versioned records shared by the scanner, capture adapters and planner."""

import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

type Span = tuple[int, int, int, int]  # start line, UTF-8 column, end line, column
type Mode = Literal["sync", "async", "unknown"]
type Lane = Literal["loop", "worker", "sync", "unknown"]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    version: Literal[1] = 1

    def json_line(self) -> str:
        return json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


class Site(Record):
    id: str
    path: str
    source_hash: str
    span: Span
    await_span: Span | None = None
    function: str
    coroutine: bool
    method: str
    binding: str
    mode: Mode


class Inventory(Record):
    sites: tuple[Site, ...]
    diagnostics: tuple[str, ...] = ()
    files: int


class Execution(Record):
    kind: Literal["execution"] = "execution"
    invocation: str
    site_id: str | None
    origin: str | None = None
    scope_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    adapter: Literal["sqlalchemy", "sqlite3", "aiosqlite", "psycopg", "django"]
    backend: str
    driver: str
    mode: Mode
    lane: Lane
    operation: Literal["SELECT", "INSERT", "UPDATE", "DELETE", "OTHER"]
    duration_ns: int = Field(ge=0)
    outcome: Literal["ok", "error", "cancelled", "incomplete"]
    many: bool = False
    template: str | None = None
    fingerprint: str | None = None


class Summary(Record):
    kind: Literal["summary"] = "summary"
    recorded: int = Field(ge=0)
    dropped: int = Field(ge=0)


class Finding(Record):
    site: Site
    observations: int
    elapsed_ns: int
    lanes: tuple[Lane, ...]
    modes: tuple[Mode, ...]
    operations: dict[str, int]
    outcomes: dict[str, int]
    connectors: tuple[str, ...]
    reason: str


class Edit(Record):
    path: str
    source_hash: str
    result_hash: str
    sites: tuple[str, ...]
    diff: str


class Plan(Record):
    rule: Literal["core-buffered-read-v1"] = "core-buffered-read-v1"
    findings: tuple[Finding, ...]
    edits: tuple[Edit, ...]
    diagnostics: tuple[str, ...]
    unmatched: int
    dropped: int

    @property
    def diff(self) -> str:
        return "".join(edit.diff for edit in self.edits)


def source_path(root: Path, relative: str) -> Path:
    root = root.resolve(strict=True)
    path = root / relative
    if (
        Path(relative).is_absolute()
        or ".." in Path(relative).parts
        or path.resolve() != path
        or path.suffix != ".py"
        or not path.is_file()
    ):
        raise ValueError(f"Unsafe or missing Python source path: {relative}")
    return path
