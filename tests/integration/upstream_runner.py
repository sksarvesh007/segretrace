"""Executed with the pinned template's own interpreter and dependencies."""

import json
import os
from collections import Counter
from pathlib import Path

import pytest
from app.core.db import engine
from app.main import app
from sqlalchemy import event

from segretrace import capture, origin, plan

assert engine.url.host == "127.0.0.1"
assert engine.url.port == int(os.environ["POSTGRES_PORT"])
assert engine.url.database == os.environ["POSTGRES_DB"]


@app.middleware("http")
async def label(request, call_next):
    if "/items" in request.url.path:
        with origin(f"{request.method} items"):
            return await call_next(request)
    return await call_next(request)


root = Path.cwd() / "app"
executions = Counter()


@event.listens_for(engine, "before_cursor_execute")
def count(*_):
    executions["sql"] += 1


with capture(root) as log:
    result = pytest.main(["-q", "tests/api/routes/test_items.py"])
if result:
    raise SystemExit(result)
report = plan(root, log)
sites = {site.id: site for site in log.inventory.sites}
observed = [event for event in log.events if event.origin]
items = [
    event
    for event in observed
    if event.site_id in sites and sites[event.site_id].path == "api/routes/items.py"
]
print(
    f"{len(observed)} SQL executions in item requests, {len(items)} linked to item handlers, "
    f"{report.unmatched} unmatched in full run, {report.dropped} dropped"
)
assert (
    len(log.events)
    == executions["sql"]
    == sum(f.observations for f in report.findings) + report.unmatched
)
assert items and {item.lane for item in items} == {"worker"}
assert {item.mode for item in items} == {"sync"}
assert not report.edits and not report.dropped
print(
    json.dumps(
        {
            "suite": "tests/api/routes/test_items.py",
            "executions": executions["sql"],
            "unmatched": report.unmatched,
            "dropped": report.dropped,
            "edits": len(report.edits),
            "item_requests_sql": len(observed),
            "item_requests_matched": sum(item.site_id in sites for item in observed),
            "item_handler_sql": len(items),
            "item_requests_mode_lane": Counter(f"{e.mode}/{e.lane}" for e in observed),
        }
    )
)
