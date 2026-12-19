"""Advisories for async database calls that never get as far as the driver."""

import ast
from itertools import groupby
from pathlib import Path

from ..models import Record, Site, digest, source_path
from .scan import scan, span

_SESSION = {
    "execute",
    "scalar",
    "scalars",
    "get",
    "flush",
    "commit",
    "rollback",
    "merge",
    "refresh",
    "delete",
    "stream",
    "stream_scalars",
}
_CONNECTION = {"execute", "scalar", "scalars", "exec_driver_sql", "commit", "rollback"}
_CURSOR = {"execute", "executemany", "fetchone", "fetchmany", "fetchall"}
# Only methods that actually need awaiting. For example AsyncSession.add is synchronous,
# Psycopg's stream is an async generator, and a SQLAlchemy Result is normally buffered.
_METHODS = {
    "sqlalchemy.AsyncSession": _SESSION,
    "sqlalchemy.ext.asyncio.AsyncSession": _SESSION,
    "sqlalchemy.ext.asyncio.session.AsyncSession": _SESSION,
    "sqlmodel.ext.asyncio.session.AsyncSession": _SESSION | {"exec"},
    "sqlalchemy.AsyncConnection": _CONNECTION,
    "sqlalchemy.ext.asyncio.AsyncConnection": _CONNECTION,
    "sqlalchemy.ext.asyncio.engine.AsyncConnection": _CONNECTION,
    "psycopg.AsyncConnection": {"execute", "commit", "rollback"},
    "psycopg.AsyncCursor": _CURSOR,
    "aiosqlite.Connection": {
        "execute",
        "executemany",
        "executescript",
        "execute_insert",
        "execute_fetchall",
        "commit",
        "rollback",
    },
    "aiosqlite.Cursor": _CURSOR | {"executescript"},
}


class AwaitReview(Record):
    files: int
    discarded: tuple[Site, ...]
    diagnostics: tuple[str, ...]


def review_awaits(root: str | Path = ".") -> AwaitReview:
    """Find bare calls on recognized async database receivers without importing the app."""
    inventory = scan(root)
    diagnostics = list(inventory.diagnostics)
    discarded = []
    candidates = (
        site
        for site in inventory.sites
        if site.coroutine and not site.await_span and site.method in _METHODS.get(site.binding, ())
    )
    for relative, group in groupby(candidates, key=lambda site: site.path):
        sites = list(group)
        try:
            data = source_path(Path(root), relative).read_bytes()
            if digest(data) != sites[0].source_hash:
                diagnostics.append(f"{relative}: source changed during review")
                continue
            tree = ast.parse(data, filename=relative)
        except (OSError, SyntaxError, ValueError, RecursionError) as exc:
            diagnostics.append(f"{relative}: {type(exc).__name__}")
            continue
        # Exact expression statements only. An unawaited call can legitimately be
        # returned, assigned, scheduled, or consumed by an async context manager.
        bare = {
            span(node.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
        }
        discarded.extend(site for site in sites if site.span in bare)
    return AwaitReview(
        files=inventory.files, discarded=tuple(discarded), diagnostics=tuple(diagnostics)
    )
