"""Optional aggregate workload evidence. Aggregates never authorize source edits."""

from collections import Counter
from decimal import Decimal
from typing import Literal

from ..models import Record


class Statement(Record):
    user_id: int
    query_id: int
    top_level: bool
    calls: int
    elapsed_ms: Decimal


class Snapshot(Record):
    server_alias: str
    database_id: int
    reset: str
    statements: tuple[Statement, ...]


def snapshot(connection, server_alias: str):
    """Read PostgreSQL 16 counters for this database without retrieving SQL text."""
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT oid, stats_reset, dealloc
            FROM pg_database CROSS JOIN pg_stat_statements_info
            WHERE datname = current_database()
        """)
        db, reset, evictions = cursor.fetchone()
        cursor.execute(
            """
            SELECT userid, queryid, toplevel, calls, total_exec_time::numeric
            FROM pg_stat_statements(false)
            WHERE dbid = %s AND queryid IS NOT NULL
            ORDER BY userid, queryid, toplevel
        """,
            (db,),
        )
        statements = tuple(
            Statement(user_id=user, query_id=query, top_level=top, calls=calls, elapsed_ms=elapsed)
            for user, query, top, calls, elapsed in cursor
        )
    return Snapshot(
        server_alias=server_alias,
        database_id=db,
        reset=f"{reset.isoformat()}/{evictions}",
        statements=statements,
    )


def delta(before: Snapshot, after: Snapshot):
    if (before.server_alias, before.database_id, before.reset) != (
        after.server_alias,
        after.database_id,
        after.reset,
    ):
        raise ValueError("Snapshot scope changed or counters reset")
    previous = {(s.user_id, s.query_id, s.top_level): s for s in before.statements}
    changes = []
    for item in after.statements:
        old = previous.pop((item.user_id, item.query_id, item.top_level), None)
        if old:
            item = item.model_copy(
                update={
                    "calls": item.calls - old.calls,
                    "elapsed_ms": item.elapsed_ms - old.elapsed_ms,
                }
            )
        if item.calls < 0 or item.elapsed_ms < 0:
            raise ValueError("Statement counters decreased")
        if item.calls:
            changes.append(item)
    if previous:
        raise ValueError("Missing statements in second snapshot")
    return sorted(changes, key=lambda s: (-s.elapsed_ms, s.user_id, s.query_id, s.top_level))


class SpanCount(Record):
    backend: Literal["postgresql", "sqlite", "mysql", "other"]
    operation: Literal["SELECT", "INSERT", "UPDATE", "DELETE", "OTHER"]
    calls: int


def db_operation(attrs):
    """Coarsen modern and legacy DB attributes without using SQL or span names."""
    backend = attrs.get("db.system.name") or attrs.get("db.system")
    if not backend:
        return None
    if backend not in {"postgresql", "mysql", "sqlite"}:
        backend = "other"
    op = (attrs.get("db.operation.name") or attrs.get("db.operation") or "").upper()
    if op not in {"SELECT", "INSERT", "UPDATE", "DELETE"}:
        op = "OTHER"
    return backend, op


def import_otlp(payload: dict) -> tuple[SpanCount, ...]:
    """Summarize OTLP JSON database client spans using only allowlisted attributes."""
    counts = Counter()
    for resource in payload["resourceSpans"]:
        for scope in resource["scopeSpans"]:
            for span in scope["spans"]:
                if span.get("kind") not in (3, "SPAN_KIND_CLIENT"):
                    continue
                attrs = {
                    a["key"]: a["value"].get("stringValue")
                    for a in span.get("attributes", [])
                    if a["key"]
                    in {"db.system", "db.system.name", "db.operation", "db.operation.name"}
                }
                key = db_operation(attrs)
                if key:
                    counts[key] += 1
    return tuple(SpanCount(backend=b, operation=o, calls=n) for (b, o), n in sorted(counts.items()))
