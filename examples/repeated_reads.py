"""Run with python examples/repeated_reads.py from the installed checkout."""

import sqlite3
from contextlib import closing
from pathlib import Path

from segretrace import audit, capture, origin


def load_separately(db, ids):
    return [db.execute("SELECT name FROM items WHERE id = ?", (key,)).fetchone()[0] for key in ids]


def load_together(db, ids):
    placeholders = ",".join("?" for _ in ids)
    rows = db.execute(f"SELECT id, name FROM items WHERE id IN ({placeholders})", ids).fetchall()
    by_id = dict(rows)
    return [by_id[key] for key in ids]


def main():
    root = Path(__file__).parent
    ids = list(reversed(range(10)))
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT)")
        connection.executemany("INSERT INTO items VALUES (?, ?)", ((i, str(i)) for i in ids))
        with capture(root) as log:
            db = log.driver(connection)
            with origin("GET /items"):
                separate = load_separately(db, ids)
            with origin("GET /items"):
                together = load_together(db, ids)
        if separate != together:
            raise AssertionError("Different results")
        report = audit(root, log)
        for issue in report.issues:
            print(issue.category, issue.site.function, issue.occurrences)
        print(f"{report.executions} calls, {report.unmatched} unmatched, {report.dropped} dropped")


if __name__ == "__main__":
    main()
