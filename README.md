# Segretrace

Segretrace is a self-hosted Python library and CLI for finding database calls that block an asyncio event loop. It connects each observed SQL execution to the Python function and line that issued it when the source matches. It also reports repeated reads and slow, failed or incomplete executions.

The analyzer runs locally using Python syntax, runtime observations and deterministic rules. It makes **no LLM calls**. A small subset of SQLAlchemy Core reads can be converted to async after reviewing a proposed diff.

[Setup](#setup) · [Findings](#verified-findings) · [Analyze an application](#analyze-an-application) · [Tracing services](#connect-a-tracing-service) · [Benchmarks](#benchmarks)

## Setup

### 1. Get the source

Use macOS or Linux with Git and [uv](https://docs.astral.sh/uv/getting-started/installation/). The examples use a POSIX shell. The first walkthrough uses in-memory SQLite and needs no database server, credentials or tracing backend.

```sh
git clone https://github.com/sksarvesh007/segretrace.git
cd segretrace
uv --version
```

### 2. Install Python and dependencies

Use [CPython 3.12](https://docs.astral.sh/uv/guides/install-python/) for the tested configuration. The lockfile includes development dependencies. The extras install the PostgreSQL and async SQLite drivers.

```sh
uv python install 3.12
uv sync --locked --all-extras
. .venv/bin/activate
segretrace --help
python -m pytest -q tests/unit
```

Run the activation command again when opening a new shell. Alternatively, prefix commands with `uv run` from the checkout.

### 3. Trace two SQLite reads

The [demo](examples/sqlite_demo.py) calls the same synchronous function twice. One call runs directly on the event loop. The other runs on a worker thread.

```sh
run_dir=$(mktemp -d)
segretrace scan --root examples
segretrace trace --root examples -o "$run_dir/demo.trace.jsonl" -- examples/sqlite_demo.py
segretrace audit --root examples "$run_dir/demo.trace.jsonl"
segretrace plan --root examples "$run_dir/demo.trace.jsonl"
```

Both reads return 42. Expect **two executions, one `sync_on_loop` signal, zero unmatched and zero dropped**. The plan reports `mixed_execution_contexts` for `read_value` because the same call site ran in two contexts. It leaves the file unchanged. Other functions in the examples directory appear as `unobserved`.

### 4. Test PostgreSQL and the migration workflow

This step is optional for SQLite and remote trace reports. Install PostgreSQL 16 with `initdb`, `pg_ctl`, `postgres` and the `pg_stat_statements` extension. On macOS with Homebrew, run

```sh
brew install postgresql@16
export PG_BIN="$(brew --prefix postgresql@16)/bin"
```

On Linux, install the PostgreSQL 16 server and matching contributed extensions through your distribution. If auto-detection fails, set `PG_BIN` to the directory containing the PostgreSQL 16 binaries, for example `/usr/lib/postgresql/16/bin` on Debian-based systems.

Run as an ordinary OS user. The [lab](tests/lab.py) creates a temporary loopback cluster, seeds it and shuts it down. It does not require an existing database.

```sh
python -m pytest -q -rs tests/integration/test_postgres.py
python -m pytest -q
```

Check the skip summary if the PostgreSQL tests do not run. The lab exercises [mixed.py](examples/mixed.py) on separate seeded databases, verifies the [expected diff](tests/fixtures/mixed.diff), compares HTTP responses, tests cancellation and errors, and checks that a second plan has no edits.

## Verified findings

The investigations below established performance and correctness defects. **No security vulnerability or exploit was confirmed.** Segretrace supplied execution evidence. Source review and regression tests established the causes. The upstream patches were prepared separately with coding assistance. The CLI does not automatically file pull requests.

### Open WebUI — synchronous SQL inside an async route

The [0.8.12 folder route](https://github.com/open-webui/open-webui/blob/v0.8.12/backend/open_webui/routers/folders.py#L48-L70) called a [synchronous ORM query](https://github.com/open-webui/open-webui/blob/v0.8.12/backend/open_webui/models/folders.py#L155-L158) on the event-loop thread. Time spent waiting for the database could delay other coroutines on that loop. [Version 0.9.0](https://github.com/open-webui/open-webui/blob/v0.9.0/backend/open_webui/models/folders.py#L158-L161) already awaited the query. No upstream change was needed.

The fixture ran the two releases' actual folder router and model with local test dependencies and SQLite. The [audit comparison](docs/benchmarks/audit-smoke.json) flagged 20 of 20 older requests and zero of 20 newer requests. It did not exercise the full Open WebUI deployment.

### SQLAdmin — a discarded query for relationship choices

[The relationship form builder](https://github.com/smithyhq/sqladmin/blob/8a4d9e1fcb724208b2bb7e80f252c7ed31b49282/sqladmin/forms.py#L207-L249) evaluated an awaited default before calling `dict.setdefault`. Even when the caller supplied choices, it loaded and formatted every related row. With 1,000 synthetic users, the proposed fix reduced the SELECT count from one to zero for both a custom list and an empty list. Omitting the key still loaded all 1,000 choices in one SELECT.

[PR #1204](https://github.com/smithyhq/sqladmin/pull/1204) · [Reproduction](docs/benchmarks/reproduce_sqladmin.py) · [Before](docs/benchmarks/sql-trace-before.jsonl) · [After](docs/benchmarks/sql-trace-after.jsonl)

### Advanced Alchemy — page bounds discarded the count

[The query repository](https://github.com/litestar-org/advanced-alchemy/blob/f4750aa83a7cab1817ec4b412961681494ca9474/advanced_alchemy/repository/_async.py#L3725-L3748) kept `LIMIT` and `OFFSET` on an aggregate count. An offset of one skipped the sole result row. A zero limit also suppressed it. The SQL executed successfully, so detecting the failure required checking the application result.

[PR #965](https://github.com/litestar-org/advanced-alchemy/pull/965) clears pagination and ordering on the count while retaining them on the data page. It covers sync and async `count()` and the two-query path of `get_many_and_count()`. Six regression cases failed on the original revision. The patched [repository tests](docs/benchmarks/patches/advanced-alchemy.patch) passed all 386 cases locally.

### Segretrace — source attribution and performance limits

The original scanner indexed `db.query(...)` while the SQL executed at the outer `.all()`. It recorded all 5,200 older Open WebUI reads but linked none of them to a line. After indexing supported terminal calls on recognizable query chains, a [fresh retest](docs/benchmarks/webui-retest.json) linked **5,200 of 5,200** reads to `FolderTable.get_folders_by_user_id`. Old unmatched traces require fresh capture.

The old 256-entry parser cache missed every file on repeated scans of Django, Superset and Dify. It now retains at most 16,384 file revisions and 65,536 candidate sites per process. Each scan still reads and hashes files to detect edits, including changes that preserve size and timestamp. The cache holds site metadata and hashes, without the source bytes. New CLI processes start cold. See [measurements](#benchmarks).

## Analyze an application

### 1. Install Segretrace in the application's test environment

From the Segretrace checkout, build a wheel. Replace the example application path with your checkout. Use a disposable branch and a test database, since `trace` executes the supplied program with its usual permissions.

```sh
wheel_dir=$(mktemp -d)
uv build --wheel --out-dir "$wheel_dir"
cd /path/to/your/application
. .venv/bin/activate
uv pip install --python "$VIRTUAL_ENV/bin/python" "$wheel_dir"/segretrace-*.whl
```

The application environment needs its own test dependencies and database driver. Run the remaining commands from that same application directory and use the same source revision for capture and analysis.

### 2. Scan, capture and audit

```sh
run_dir=$(mktemp -d)
segretrace scan --root .
segretrace trace --root . -o "$run_dir/before.trace.jsonl" -- -m pytest -q
segretrace audit --root . --slow-ms 50 "$run_dir/before.trace.jsonl"
segretrace plan --root . "$run_dir/before.trace.jsonl" -o "$run_dir/review.plan.json"
```

`scan` reads source without importing the app. Replace `-m pytest -q` with the module or script that exercises your workload. Add `--json` to `scan`, `audit` or `plan` for machine-readable output. Use a fresh output path each time.

| Audit signal | What to check |
| --- | --- |
| `sync_on_loop` | A synchronous driver ran on an active event loop. Check the call path and session ownership. |
| `repeated_read` | One source site made at least five successful individual SELECT calls in one explicit scope. Check for a loop that could fetch the same data in a single query. |
| `slow_execution` | An execution reached the duration threshold, 100 ms by default. Check query plans, locks and the workload. |
| `execution_error` | A database operation failed. Correlate the event with the test or application logs. |
| `incomplete` | Capture ended with work in flight. Allow requests to finish and capture again. |

One execution can trigger several signals. Unmatched events still appear in the audit. Dropped events block migration planning for the affected batch. Use one capture per process and a unique trace path per worker. Pass multiple trace files to `audit` or `plan` to aggregate them.

To enable repeated-read detection, wrap each request or job in its own `with origin("GET /items"):` block as shown in the [Python API](#python-api). The label is stored verbatim. A fresh opaque ID keeps overlapping requests with the same label separate. Unscoped records, older traces without the ID, unmatched sites, batch operations and failures do not count toward this signal. It flags a possible N+1 pattern. It cannot establish identical SQL, parameters or database instances.

Use `--repeat-threshold 3` to change the minimum. Counts include all qualifying calls, including those before the threshold was reached. `peak_reads` shows the largest group at that site. The audit tracks up to 50,000 recent combinations of scope, site, adapter, backend and driver per trace shard. An eviction produces a diagnostic because counts may be low. Adjust `--max-groups` for larger workloads.

Run `python examples/repeated_reads.py` for a self-contained comparison. The demo checks that ten individual reads and a single batched read return the same items in the same order. Only the loop should trigger `repeated_read`.

### 3. Review and optionally apply a patch

Read the diff printed by `plan`. The current rule accepts a locally owned SQLAlchemy Core engine, a simple buffered SELECT in an existing top-level coroutine, and observed synchronous PostgreSQL access through Psycopg 3 on the event loop. Verify the dialect and ownership across deployments. Shared sessions, writes, streaming, SQLite and general ORM migrations are outside this rule.

Only run `apply` on a reviewed plan with eligible edits and a clean working tree.

```sh
segretrace apply --root . "$run_dir/review.plan.json"
git diff
segretrace trace --root . -o "$run_dir/after.trace.jsonl" -- -m pytest -q
segretrace audit --root . --slow-ms 50 "$run_dir/after.trace.jsonl"
segretrace plan --root . "$run_dir/after.trace.jsonl"
```

Compare results and errors, then check that the intended edit no longer appears. The public application benchmarks produced no automatic rewrites. The controlled PostgreSQL lab exercises the supported conversion.

## Connect a tracing service

Use a backend's query endpoint and an existing service name. Supply credentials through environment variables using your secret manager. Remote addresses require HTTPS. Loopback also accepts HTTP. Use `--ca-file` for a private certificate authority.

| Provider | Local example | Authentication example | Environment variables |
| --- | --- | --- | --- |
| Jaeger Query v3 | `http://127.0.0.1:16686` | `--auth bearer` | `SEGRETRACE_TOKEN` |
| Grafana Tempo | `http://127.0.0.1:3200` | `--auth basic` | `SEGRETRACE_USERNAME` and `SEGRETRACE_PASSWORD` |
| Zipkin v2 | `http://127.0.0.1:9411` | `--auth api-key` | `SEGRETRACE_API_KEY` |

Choose the authentication method your gateway accepts. All three support the listed methods and `--auth none`. Replace the host, tenant and service in these examples. Start with `--check`, then remove it for a report.

```sh
segretrace connect jaeger --endpoint https://jaeger.example.org --service orders --auth bearer --check
segretrace connect jaeger --endpoint https://jaeger.example.org --service orders --auth bearer --root .
segretrace connect tempo --endpoint https://tempo.example.org --service orders --auth basic --tenant team-a --root .
segretrace connect zipkin --endpoint https://zipkin.example.org --service orders --auth api-key --lookback 3600 --json
```

The default window is 15 minutes. Remote reports are read-only. A source location from a span cannot prove which Python thread ran a call. Use native capture to evaluate migrations.

## Python API

```python
from segretrace import audit, capture, origin, plan

with capture("src") as log:
    with origin("inventory refresh"):
        run_inventory_refresh()  # Replace with your application call.

print(audit("src", log, slow_ms=50).json_line())
print(plan("src", log).diff)
```

SQLAlchemy engines are observed automatically during capture. For direct SQLite, aiosqlite or Psycopg 3 calls, use `log.driver(connection).execute(...)` or `executemany(...)`. Await asynchronous calls and keep the original connection for transaction control and cleanup.

For synchronous Django workloads use the [Django execution wrapper](https://docs.djangoproject.com/en/5.2/topics/db/instrumentation/) on the connection in the thread doing the work. Apply it separately to each database alias you need. It records cursor-level evidence. ORM calls may be unmatched when the executing code falls outside your scan root. Django events are ineligible for automated migration.

```python
from django.db import connection
from segretrace import audit, capture, origin

with capture("src") as log, log.django(connection), origin("GET /items"):
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
        print(cursor.fetchone())

print(audit("src", log).json_line())
```

The default recorder omits raw SQL, bind values, credentials and returned rows. Origin labels are stored verbatim. Use stable labels without identifiers or secrets. Plans contain source excerpts. Keep traces and plans in access-controlled storage outside version control.

## Benchmarks

### Repositories above 50,000 GitHub stars

The [source manifest](benchmarks/public/large.json) pins the repositories, subdirectories, GitHub star counts at selection, and Python tree hashes. The [paired scans](docs/benchmarks/large-repos.json) compare the scanner with [6efb1fd](https://github.com/sksarvesh007/segretrace/commit/6efb1fd420b5e615f6440746feb4e430bf7caaf8). Each version ran three cold and repeat pairs per tree on macOS arm64 with CPython 3.14.2. Cold means an empty scanner cache. Timings include reads and hashing, exclude downloads and serialization, and leave OS file caching enabled. The benchmark checks the full inventory hash, including diagnostics. A candidate call in source requires runtime evidence before drawing conclusions about database behavior.

Run the static benchmark from this checkout. It downloads archives using curl and reads only regular Python sources. Use Python 3.14 for the newest syntax in Dify and Home Assistant. Python 3.12 reported one syntax diagnostic in each. The optional comparison uses an earlier trusted checkout, and the live star check needs access to GitHub's public API.

```sh
baseline=$(mktemp -d)
git archive 6efb1fd src | tar -x -C "$baseline"
uv run --python 3.14 --locked python -m benchmarks.public.large --baseline-src "$baseline/src" --refresh-stars
```

### Earlier measurements

The [baseline data](docs/benchmarks/results.json) covers 2,125 Python files across six repositories and seven revisions or source trees. The HTTP workloads used 26,000 control and 26,000 traced requests. Segretrace recorded 46,800 SQL executions with zero drops. The original 5,200 unmatched calls came from one legacy ORM expression, covered in the separate retest above.

| Workload | Client threads | Control p95 | Traced p95 | Change |
| --- | ---: | ---: | ---: | ---: |
| FastAPI template | 1 | 2.315 ms | 2.392 ms | +3.34% |
| FastAPI template | 12 | 33.235 ms | 34.879 ms | +4.95% |
| Flaskr | 1 | 0.382 ms | 0.464 ms | +21.35% |
| Open WebUI 0.8.12 | 1 | 0.899 ms | 1.008 ms | +12.14% |
| Open WebUI 0.9.0 | 1 | 0.996 ms | 1.074 ms | +7.83% |

These are medians of four batch p95 values per condition, using local test clients on macOS arm64 with Python 3.12. A separate synthetic burst of 5,200 tasks sharing 12 PostgreSQL connections measured 1,286.7 ms traced p95, mostly pool wait. Tracing overhead exceeded the 10% target in both synthetic runs. Employee count alone cannot predict deployment capacity.

Run these optional commands from the Segretrace checkout. Public benchmarks need `curl` and internet access. The static scan reads files only. The HTTP and upstream tests execute pinned third-party code, so use an isolated test environment.

```sh
python -m benchmarks.public.scan
python -m benchmarks.public webui-before webui-after --pairs 1 --requests 20
python -m benchmarks.public flaskr webui-before webui-after template
python -m benchmarks.public template --concurrency 12
python -m tests.integration.upstream
python -m tests.integration.flaskr_runner
python -m tests.integration.public_sources --native --postgres
python -m benchmarks.load --concurrency 64
python -m benchmarks.load --concurrency 5200
```

## Offline installation

On a connected build host matching the target OS, architecture and Python version, run `python ops/wheelhouse.py dist/wheelhouse`. Choose a new output directory. Transfer the resulting folder to the isolated host, then run the following from its parent directory.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install --no-index --find-links wheelhouse --require-hashes -r wheelhouse/requirements.txt
.venv/bin/segretrace --help
```
