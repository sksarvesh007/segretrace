import json

from segretrace import review_awaits, scan
from segretrace.cli import main


def test_bare_coroutine_calls_and_aliases(tmp_path, capsys):
    (tmp_path / "calls.py").write_text("""
from sqlalchemy.ext.asyncio import AsyncSession as DB
from sqlmodel.ext.asyncio.session import AsyncSession as ModelSession
from psycopg import AsyncCursor
import aiosqlite

raise RuntimeError("must never import")

async def run(db: DB, model: ModelSession, cur: AsyncCursor):
    alias = db
    alias.execute("secret")
    model.exec(query)
    cur.fetchone()
    async with aiosqlite.connect(":memory:") as other:
        other.commit()
    db = some_unknown_value()
    db.rollback()
""")
    original = scan(tmp_path)
    assert main(["review-awaits", "--root", str(tmp_path), "--json"]) == 1
    data = capsys.readouterr().out
    assert "secret" not in data
    sites = json.loads(data)["discarded"]
    assert [s["method"] for s in sites] == ["execute", "exec", "fetchone", "commit"]
    assert all(s["function"] == "run" for s in sites)
    assert scan(tmp_path) == original


def test_consumed_or_unknown_calls_do_not_trigger(tmp_path):
    (tmp_path / "app.py").write_text("""
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from psycopg import AsyncCursor
import aiosqlite

async def ok(db: AsyncSession, cur: AsyncCursor, slow: Session, unknown):
    await db.rollback()
    pending = db.execute("x")
    queue.create_task(db.commit())
    db.add(row)
    slow.execute("y")
    cur.stream("x")
    unknown.execute("z")
    async with aiosqlite.connect(":memory:") as other:
        async with other.execute("q") as cursor:
            pass
    def nested():
        db.commit()
    def shadow(db):
        db.execute("z")
    return db.execute("y")
""")
    assert review_awaits(tmp_path).discarded == ()
    assert main(["review-awaits", "--root", str(tmp_path)]) == 0
    (tmp_path / "bad.py").write_text("def :")
    assert main(["review-awaits", "--root", str(tmp_path)]) == 1
