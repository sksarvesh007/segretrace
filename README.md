# Segretrace

Segretrace maps SQLAlchemy executions to Python functions and identifies synchronous database calls running on an asyncio event loop. It can generate and apply a reviewed patch for a small SQLAlchemy Core read pattern. The library runs on your infrastructure and uses Python syntax, execution evidence and deterministic rules with zero LLM calls.

## Investigate database performance

Benchmark tooling includes public-project scans and reproducible workloads under `benchmarks/` and `docs/benchmarks/`.

After recording a trace, use the read-only audit command to flag synchronous SQL on an event loop, failed or incomplete executions and calls crossing a duration threshold. The default is 100 ms.

```sh
segretrace audit --root . --slow-ms 50 test.trace.jsonl
segretrace audit --root . --json test.trace.jsonl
```

The library equivalent is `audit(root, trace, slow_ms=50)`. Each category is counted independently, so a single slow, failed call can produce multiple signals. Unmatched events retain their signals without a source location. Review the surrounding code and reproduce the behavior before treating a signal as a defect. Audit never edits code or opens pull requests.

## Connect an existing tracing service

Use Jaeger, Grafana Tempo or Zipkin directly. Install the package in your analysis environment, then specify the query endpoint and service name. For example, with a Bearer token supplied through `SEGRETRACE_TOKEN`, run

```sh
segretrace connect jaeger --endpoint https://traces.example.org --service orders --auth bearer --check
segretrace connect jaeger --endpoint https://traces.example.org --service orders --auth bearer --root .
```

The second command summarizes database calls, errors and elapsed time from the last 15 minutes. The optional checkout enables source matching. Provider clients and authentication handling live in `src/segretrace/connectors/`.

## Try the full workflow

Use CPython 3.12, uv and PostgreSQL 16 binaries on macOS or Linux. Set `PG_BIN` to a directory containing `initdb`, `pg_ctl` and `postgres` if detection fails. Run the database tests as an ordinary OS user.

```sh
uv sync --locked --all-extras
uv run segretrace scan --root examples
uv run python -m pytest -q tests/integration/test_postgres.py
```

The test creates a temporary cluster, seeds independent databases and runs [the mixed workload](examples/mixed.py) from a disposable checkout. It verifies a CLI patch, HTTP response parity, cancellation under a database lock, SQL error handling, a clean second plan, and cluster cleanup. The example expects the lab's seeded database.

## Trace your own app

Install the wheel with your application's Python dependencies. Run the following commands from the checkout, using your usual test command after `--`. The trace command executes the supplied script or module in the current interpreter. Static scanning only reads source files.

```sh
segretrace scan --root . --json
segretrace trace --root . -o test.trace.jsonl -- -m pytest -q
segretrace plan --root . test.trace.jsonl -o review.plan.json
```

Read the displayed diff and verify the covered call paths and driver configuration. To apply it in a working copy and rerun the same workload, use a fresh output filename.

```sh
segretrace apply --root . review.plan.json
segretrace trace --root . -o after.trace.jsonl -- -m pytest -q
segretrace plan --root . after.trace.jsonl
```

The CLI uses exclusive output files and fails on stale or inconsistent edits. A saved plan contains source excerpts. Treat it like the source checkout. Offline packaging tools live under `ops/`.

## Python API

```python
from segretrace import capture, origin, plan

with capture("src", output="workload.trace.jsonl") as log:
    with origin("inventory refresh"):
        run_inventory_refresh()  # Your application's entry point

report = plan("src", log)
print(report.diff)
for finding in report.findings:
    print(finding.site.function, finding.operations, finding.lanes, finding.reason)
```

Use `scan(root)` for an inventory, `read_trace(path)` for individual records and `apply(root, report)` to write reviewed changes. Sites use repo-relative paths, source hashes and UTF-8 byte positions. The CLI displays one-based positions. Use the same root and source revision for capture and planning. If the source digest, call position or compiled function cannot be matched, the event contributes to the unmatched count.

## Supported behavior

| Input | What Segretrace does |
| --- | --- |
| SQLAlchemy 2.0 Core, ORM and SQLModel through SQLAlchemy engines | Captures cursor executions, execution mode, timing, outcome and matching source sites. Framework helpers and implicit I/O can be unmatched. |
| SQLite, aiosqlite and Psycopg 3 directly | Use `log.driver(connection_or_cursor).execute(...)` or `.executemany(...)` inside a capture. Await async operations. Keep the original object for transactions, fetches and cleanup. |
| PostgreSQL 16 counters | `snapshot(psycopg_connection, server_alias)` and `delta(before, after)` in `segretrace.connectors.workload` return aggregate evidence from `pg_stat_statements`. |
| OpenTelemetry | `import_otlp(payload)` in the same module summarizes OTLP JSON database client spans by backend and operation. |
| Jaeger Query v3, Tempo and Zipkin v2 | `connect(Connection(...))` runs a read-only query against a configured backend and returns a sanitized workload report. |
| Source migration | One local, buffered SQLAlchemy Core read inside an existing top-level coroutine, observed on PostgreSQL with synchronous Psycopg 3 on the event-loop thread. |

The first migration rule expects the ownership pattern in `examples/mixed.py::inline`. It recognizes a unique SQLAlchemy import, a module-level Core table with simple columns, an engine built from a URL argument, one connection, one `select(table)` with optional column ordering, immediate `result.all()`, and disposal in `finally`. The resulting function uses an async engine, `async with`, awaited execution and awaited disposal. The buffered result is consumed synchronously.

The URL argument must consistently select the PostgreSQL Psycopg 3 dialect across deployments. A trace establishes what happened during that run. Review other configurations before applying a patch. Shared pools, ORM sessions, writes, dynamic queries, streaming and sync caller propagation stay outside the conversion rule. The detector reports supported observations even when conversion is unavailable.

## Project layout

| Directory | Responsibility |
| --- | --- |
| `src/segretrace/analysis/` | Static discovery, evidence classification, LibCST edits and verified application |
| `src/segretrace/tracing/` | Runtime attribution, capture lifecycle, bounded background export and trace readers |
| `src/segretrace/connectors/` | Direct driver adapters, trace provider clients, authentication and workload analysis |
| `src/segretrace/models.py` and `cli.py` | Versioned data contracts and command-line entry points |
| `tests/unit/`, `tests/integration/`, `tests/fixtures/` | Rule regressions, local application runs and pinned public source cases |
| `benchmarks/` | Seeded source and trace workloads and live PostgreSQL stress tests |
| `ops/` | Offline distribution tooling |

Run `uv run python -m pytest -q` for the local suite. The optional commands `uv run python -m tests.integration.upstream` and `uv run python -m tests.integration.public_sources` fetch pinned public fixtures. The former runs the FastAPI template's item tests. The latter analyzes source without importing the projects.
