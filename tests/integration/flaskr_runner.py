"""Run the Flaskr tutorial tests with the blog and auth SQLite calls instrumented."""

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path


def exercise():
    import pytest
    from flaskr import auth, blog, db

    from segretrace import capture, plan

    class Connection:
        def __init__(self, connection):
            self.connection = connection
            self.execute = log.driver(connection).execute

        def __getattr__(self, name):
            return getattr(self.connection, name)

    def get_db():
        return Connection(db.get_db())

    root = Path.cwd() / "flaskr"
    with capture(root) as log:
        auth.get_db = blog.get_db = get_db
        result = pytest.main(["-q", "tests"])
    if result:
        raise SystemExit(result)
    report = plan(root, log)
    assert log.events and not report.dropped and not report.edits
    assert all(e.mode == "sync" and e.lane == "sync" for e in log.events)
    assert sum(f.observations for f in report.findings) + report.unmatched == log.recorded
    print(
        json.dumps(
            {
                "suite": "flaskr auth and blog",
                "executions": log.recorded,
                "unmatched": report.unmatched,
                "dropped": report.dropped,
                "edits": len(report.edits),
                "operations": Counter(e.operation for e in log.events),
                "outcomes": Counter(e.outcome for e in log.events),
            }
        )
    )


def main():
    from benchmarks.public.projects import prepare

    with prepare("flaskr") as (cwd, python, env):
        subprocess.run([python, Path(__file__).resolve(), "--worker"], cwd=cwd, env=env, check=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        exercise()
    else:
        main()
