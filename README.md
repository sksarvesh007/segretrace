# Segretrace

Segretrace is a self-hosted Python library and CLI for finding database calls that block an asyncio event loop. It connects each observed SQL execution to the Python function and line that issued it when the source matches. It also reports repeated reads and slow, failed or incomplete executions.

The analyzer runs locally using Python syntax, runtime observations and deterministic rules. It makes **no LLM calls**. A small subset of SQLAlchemy Core reads can be converted to async after reviewing a proposed diff.

[Setup](#setup) · [Findings](#verified-findings) · [Analyze an application](#analyze-an-application) · [Stress tests](#stress-test-local-paths) · [Tracing services](#connect-a-tracing-service) · [Benchmarks](#benchmarks)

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

### Open WebUI — repeated folder lookups

The [0.9.0 folder listing](https://github.com/open-webui/open-webui/blob/v0.9.0/backend/open_webui/routers/folders.py#L70-L76) loaded the user's folders and then looked up the same parent separately for each of ten children in the fixture. Across 3,000 traced requests, the audit attributed 30,000 repeated reads to [the parent lookup](https://github.com/open-webui/open-webui/blob/v0.9.0/backend/open_webui/models/folders.py#L121-L130). All of those calls were async.

A controlled local change reused the loaded folder IDs. SQL fell from **11 reads to 1 per request** with identical response bytes for this fixture. The untraced p95 fell from 4.85 ms to 1.29 ms. This experiment covers an intact single-user folder tree. It does not test concurrency, permission changes or corrupted hierarchies. A [later upstream revision](https://github.com/open-webui/open-webui/blob/1a60bc562b5f002cefe136332f30d54bfefac7c5/backend/open_webui/routers/folders.py#L140-L164) already checks parent IDs in memory.

### SQLAdmin — a discarded query for relationship choices

[The relationship form builder](https://github.com/smithyhq/sqladmin/blob/8a4d9e1fcb724208b2bb7e80f252c7ed31b49282/sqladmin/forms.py#L207-L249) evaluated an awaited default before calling `dict.setdefault`. Even when the caller supplied choices, it loaded and formatted every related row. With 1,000 synthetic users, the proposed fix reduced the SELECT count from one to zero for both a custom list and an empty list. Omitting the key still loaded all 1,000 choices in one SELECT.

[PR #1204](https://github.com/smithyhq/sqladmin/pull/1204) · [Reproduction](docs/benchmarks/reproduce_sqladmin.py) · [Before](docs/benchmarks/sql-trace-before.jsonl) · [After](docs/benchmarks/sql-trace-after.jsonl)

### Advanced Alchemy — page bounds discarded the count

[The query repository](https://github.com/litestar-org/advanced-alchemy/blob/f4750aa83a7cab1817ec4b412961681494ca9474/advanced_alchemy/repository/_async.py#L3725-L3748) kept `LIMIT` and `OFFSET` on an aggregate count. An offset of one skipped the sole result row. A zero limit also suppressed it. The SQL executed successfully, so detecting the failure required checking the application result.

[PR #965](https://github.com/litestar-org/advanced-alchemy/pull/965) clears pagination and ordering on the count while retaining them on the data page. It covers sync and async `count()` and the two-query path of `get_many_and_count()`. Six regression cases failed on the original revision. The patched [repository tests](docs/benchmarks/patches/advanced-alchemy.patch) passed all 386 cases locally. The [PostgreSQL reproduction](docs/benchmarks/reproduce_advanced_alchemy.py) also passed all six cases at [the PR revision](https://github.com/litestar-org/advanced-alchemy/commit/ad1631c51137fdb562ff02697f033722800a85f2) on PostgreSQL 16 with Psycopg 3. To repeat it, make that checkout available on `PYTHONPATH` in the development environment and run `python -m docs.benchmarks.reproduce_advanced_alchemy` from Segretrace.

### Four ORM optimizations

Segretrace counted SQL statements and objects loaded into SQLAlchemy sessions. The [local fixtures](benchmarks/public/paths.py) check the expected results on both source revisions. Each change has an upstream pull request and a regression test. The counts below come from the larger [before and after runs](docs/benchmarks/orm-paths.json).

| Upstream patch | Local workload | Work per call before → after |
| --- | --- | --- |
| [Langflow #17195](https://github.com/langflow-ai/langflow/pull/17195) | Latest job for each of two assets with 100 jobs apiece | 200 → 2 Job objects, one SELECT throughout |
| [FastCRUD #347](https://github.com/benavlabs/fastcrud/pull/347) | Existence check on a parent with 100 select-in children | 2 → 1 SELECT, 101 → 0 ORM objects |
| [Optuna #7040](https://github.com/optuna/optuna/pull/7040) | List studies in empty relational storage | 4 → 1 SELECT |
| [Starlette Admin #978](https://github.com/jowilf/starlette-admin/pull/978) | Empty primary key selection | 1 → 0 SELECTs, single-key control unchanged at 1 |

Langflow ranks job IDs per asset before loading full rows. Its proposed tie-break selects the higher ID at equal timestamps. FastCRUD projects a constant while retaining the read filters. Optuna skips the three metadata queries when there are no studies. Starlette Admin returns before accessing a session for empty input.

The Langflow, FastCRUD and Starlette Admin queries were already async. Optuna ran in a worker. The improvements come from doing less database and ORM work. The [reproduction](#reproduce-the-orm-comparisons) uses synthetic data and individual application functions.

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
segretrace review-awaits --root .
segretrace trace --root . -o "$run_dir/before.trace.jsonl" -- -m pytest -q
segretrace audit --root . --slow-ms 50 "$run_dir/before.trace.jsonl"
segretrace plan --root . "$run_dir/before.trace.jsonl" -o "$run_dir/review.plan.json"
```

`scan` reads source without importing the app. Replace `-m pytest -q` with the module or script that exercises your workload. Add `--json` to `scan`, `audit` or `plan` for machine-readable output. Use a fresh output path each time.

`review-awaits` looks for discarded calls such as a bare `session.execute(...)` on a recognized async database receiver inside an async function. These calls can leave no trace. The check covers selected SQLAlchemy, SQLModel, Psycopg and aiosqlite methods. It skips assignments, returns, arguments to other calls and unknown receivers. Check the inferred binding before adding an await. Dynamic aliases and wrappers can escape detection. Exit 1 indicates findings or scan diagnostics. Use `--json` to distinguish them.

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

For continuous integration, select which signals should fail a run. Each `--fail-on` adds a condition. The full report stays on standard output and the reason for failure goes to standard error.

```sh
segretrace audit --root . --json --fail-on sync_on_loop --fail-on repeated_read \
  --fail-on dropped --fail-on empty --fail-on diagnostics "$run_dir/before.trace.jsonl"
```

An audit exits with 1 if any selected signal occurs, 2 for invalid input, and 0 otherwise. Add `--fail-on unmatched` to require complete attribution. By default, reporting an issue leaves the exit status unchanged.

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

## Stress test local paths

Use a disposable app and test database. The suite executes trusted Python code and repeats each operation. Avoid side effects and await all work before returning. The [FastAPI demo](examples/stress_demo.py) uses in-process HTTP requests and SQLite. Run from the Segretrace checkout after setup.

```sh
run_dir=$(mktemp -d)
segretrace stress --root examples --suite examples/stress_demo.py \
  --requests 60 --concurrency 4 -o "$run_dir/paths.trace.jsonl"
segretrace plan --root examples "$run_dir/paths.trace.jsonl"
```

The demo deliberately exits **1**. Each endpoint returns 42. Of 60 traced calls, 20 invoke synchronous SQL on the loop, 20 use a worker and 20 await the async driver. The inline and worker routes share a function, so the planner reports `mixed_execution_contexts` and skips it.

For your app, supply an async context manager named `suite` that yields a mapping of static route labels to `Scenario` objects. The CLI adds the suite directory to the import path. The equivalent Python call inside your test harness is

```python
from segretrace import Scenario, stress


async def compare(fetch_items, empty_selection):
    return await stress(
        "src",
        {
            "GET /items": Scenario(fetch_items, max_sql=1, max_orm_loads=25),
            "empty selection": Scenario(empty_selection, max_sql=0, max_orm_loads=0),
        },
        requests=1000,
        concurrency=8,
    )
```

- Each function takes no arguments and returns a stable JSON-compatible result. Assert the expected result in the function. Segretrace compares each response to a serial reference for that path. A consistently wrong response can pass this comparison.
- One reference call per path precedes two round-robin batches, first untraced and then traced. `--requests` is the total per batch. Choose at least one call per path, up to 100,000 per batch and at most 512 concurrent tasks. Concurrency counts scheduled tasks within one process.
- SQLAlchemy instrumentation is automatic. Use fresh sessions to measure object loads. The ORM counter measures objects becoming persistent from a load, which can be fewer than the database rows read. Separate per-request limits apply to SQL executions and ORM loads. The tool assigns a request scope automatically. Avoid nesting another `origin` in the operation.
- Use `--json` for the report. It includes both p95s, source locations, execution contexts, planner decisions and suggestions. It omits response values. Keep labels free of sensitive data. The optional `-o` path saves a new trace for `audit` or `plan`.
- Exit **0** means all checks passed. Exit **1** flags blocking SQL, repeated reads, exceeded limits, missing evidence, recording problems or execution failures. Explicitly set `max_sql=0` for paths expected to make no queries. Slow calls are reported separately. Exit **2** indicates an invalid or aborted comparison, including response drift. Stress testing leaves the application source unchanged.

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

**19 repositories, 20,006 Python files, 21,733 candidate sites, zero parser diagnostics.** Every inventory matched the baseline. Summing the per-tree median times, cold scans took 45.57 s versus 60.25 s previously. Repeat scans within one process took 0.98 s versus 55.78 s, a **56.9×** speedup. The two cohorts ran under different loads. Part of the second cohort overlapped a generated workload. Four cold scans were slower on the first comparison. The separate six-tree rerun in the results includes all four.

| Scanned repository | Stars at selection | Files | Candidate calls | Cold ms | Repeat ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| [langgenius/dify](https://github.com/langgenius/dify/tree/5d3ca6fcb799afbe9d9e88156aac4305c518e357/api) | 163,286 | 6,195 | 15,317 | 12,278.09 | 289.12 |
| [Significant-Gravitas/AutoGPT](https://github.com/Significant-Gravitas/AutoGPT/tree/ddb62b2c8e04db15b8fee74bb5733037f09e35e0/autogpt_platform/backend/backend) | 188,605 | 4,214 | 554 | 9,692.92 | 239.82 |
| [apache/superset](https://github.com/apache/superset/tree/7f6e845dc561c7b0506058e32831294091d82d0e/superset) | 76,015 | 1,766 | 1,584 | 2,532.13 | 65.44 |
| [pandas-dev/pandas](https://github.com/pandas-dev/pandas/tree/4fb4d28caf54e4d99fce0e4bcd6a99e57f373fa3/pandas) | 50,820 | 1,449 | 253 | 5,687.72 | 71.29 |
| [langflow-ai/langflow](https://github.com/langflow-ai/langflow/tree/28adacade959d86f06041b86154a5cdefc86b3f1/src/backend/base/langflow) | 157,373 | 1,152 | 2,020 | 1,964.69 | 55.11 |
| [yt-dlp/yt-dlp](https://github.com/yt-dlp/yt-dlp/tree/c5fa3f291456b4ee6a4c04f002787515bd657630/yt_dlp) | 216,478 | 1,044 | 23 | 2,269.81 | 56.79 |
| [django/django](https://github.com/django/django/tree/5.2.12/django) | 90,206 | 883 | 332 | 985.22 | 30.69 |
| [keras-team/keras](https://github.com/keras-team/keras/tree/7970e62021ff01b9a091f1c9ed0c237b4ca22561/keras/src) | 64,495 | 817 | 7 | 3,608.01 | 41.52 |
| [scikit-learn/scikit-learn](https://github.com/scikit-learn/scikit-learn/tree/93818a7747ec0c65ffdfa55304f7aed449205c79/sklearn) | 68,579 | 677 | 7 | 2,485.53 | 33.91 |
| [ansible/ansible](https://github.com/ansible/ansible/tree/8d6e64f2b9fe2c8177b9951dac499df04227ea64/lib/ansible) | 71,814 | 589 | 22 | 1,112.73 | 29.77 |
| [OpenHands/OpenHands](https://github.com/OpenHands/OpenHands/tree/0.57.0/openhands) | 95,830 | 382 | 20 | 515.92 | 17.99 |
| [open-webui/open-webui](https://github.com/open-webui/open-webui/tree/v0.9.0/backend/open_webui) | 161,431 | 237 | 1,209 | 665.55 | 9.77 |
| [scrapy/scrapy](https://github.com/scrapy/scrapy/tree/585bfeca02fe6a089d431439958ff8b7c7ac610c/scrapy) | 65,934 | 209 | 8 | 495.08 | 11.84 |
| [langchain-ai/langchain](https://github.com/langchain-ai/langchain/tree/849d7189db394b0287395d54f295448929a2f0b3/libs/core/langchain_core) | 150,949 | 188 | 12 | 722.11 | 16.59 |
| [Comfy-Org/ComfyUI](https://github.com/Comfy-Org/ComfyUI/tree/c4af008f71b4fc03ee2c9c168895dc0816355c55/app) | 151,908 | 56 | 166 | 241.11 | 3.95 |
| [home-assistant/core](https://github.com/home-assistant/core/tree/608916eb925fa66f30fb3917a28c0b9c66dfc615/homeassistant/components/recorder) | 93,005 | 53 | 197 | 125.85 | 2.19 |
| [fastapi/fastapi](https://github.com/fastapi/fastapi/tree/0.119.1/fastapi) | 105,531 | 52 | 0 | 75.04 | 2.03 |
| [pallets/flask](https://github.com/pallets/flask/tree/3.1.2/src/flask) | 73,630 | 24 | 1 | 38.31 | 0.96 |
| [psf/requests](https://github.com/psf/requests/tree/76dfda3dbbe33933fa68700320ad889a3b97aa6a/src/requests) | 54,878 | 19 | 1 | 77.33 | 1.27 |

Each link points to the tested directory. Home Assistant covers the recorder component, and several other rows cover a package or backend only. The scanner reads Python files in those trees without running the applications. A zero candidate count can mean that the code uses methods outside the scanner's supported set.

Run the static benchmark from this checkout. It downloads archives using curl and reads only regular Python sources. Use Python 3.14 for the newest syntax in Dify and Home Assistant. Python 3.12 reported one syntax diagnostic in each. The optional comparison uses an earlier trusted checkout, and the live star check needs access to GitHub's public API.

```sh
baseline=$(mktemp -d)
git archive 6efb1fd src | tar -x -C "$baseline"
UV_PROJECT_ENVIRONMENT="$baseline/env" uv run --python 3.14 --locked python -m benchmarks.public.large --baseline-src "$baseline/src" --refresh-stars
```

### Reproduce the ORM comparisons

The [report](docs/benchmarks/orm-paths.json) pins each base and patch commit, package versions and per-path counts. Each revision ran 80 calls per batch with four workers and a separate 5,200-call batch with eight workers, each with an equally sized control. In the larger traced batches, the four projects combined went from **41,600 to 18,200 SQL executions** and **1,567,800 to 13,000 ORM loads**. All 59,800 statements matched source, with no dropped or unattributed events. Each side had 20,800 traced calls. Starlette Admin splits its batch evenly between empty and single-key requests.

The measurements cover focused functions on temporary SQLite databases. Langflow's fixture imports the jobs package without starting the platform. Other machine activity and host pauses affected timing. Compare statement and object counts here. These runs establish neither production latency nor capacity for 5,200 concurrent users. Langflow is the only repository in this four-patch set above 50,000 stars at selection.

To reproduce Langflow from this checkout, use an isolated environment and inspect the fetched code before executing it. Check the two hashes printed below against the report if the PR changes.

```sh
lab=$(mktemp -d)
uv venv --python 3.12 "$lab/env"
uv pip install --python "$lab/env/bin/python" '.[sqlite]' 'sqlmodel==0.0.51' 'sqlalchemy==2.0.45'
git init -q "$lab/source"
git -C "$lab/source" remote add origin https://github.com/langflow-ai/langflow.git
git -C "$lab/source" sparse-checkout set src/backend/base/langflow/services/database/models/jobs
git -C "$lab/source" fetch --filter=blob:none --depth=2 origin refs/pull/17195/head
git -C "$lab/source" checkout --detach FETCH_HEAD
git -C "$lab/source" rev-parse HEAD HEAD^
git -C "$lab/source" worktree add --detach "$lab/before" HEAD^
for version in before source; do
  "$lab/env/bin/python" -m benchmarks.public.paths langflow "$lab/$version" \
    --requests 80 --concurrency 4 > "$lab/$version.json"
done
```

Compare `paths[0].peak_orm_loads` in the two JSON files. Expect 200 on the base and 2 on the patch. Replace the last two arguments with `--requests 5200 --concurrency 8` for the larger run. The benchmark module emits JSON even when the original revision exceeds a budget. Check its `passed` field. To exercise `fastcrud`, `optuna` or `starletteadmin`, run the same module with that name and its checkout in an environment containing the corresponding project's dependencies and Segretrace.

### HTTP and database workloads

A [repeat on December 19](docs/benchmarks/http-retest.json) ran two pairs of 500 requests per workload on the updated tracer. All 17,000 SQL executions from 7,000 traced requests matched source. Response checks passed with zero dropped events and zero proposed edits.

The [HTTP results](docs/benchmarks/http-large.json) include two earlier tuning passes and the final comparison below. The final seven workloads on Python 3.12 used four pairs of 750 requests each. In total, 21,000 controls and 21,000 traced requests produced **51,000 matched SQL executions, zero unmatched, zero drops and zero automatic edits** in the traced batches. The benchmark checks response parity and execution context. Reported latencies are medians of per-batch p95s on a local machine. Small differences can be timing noise.

| Workload | SQL per request | Control p95 | Traced p95 | Change |
| --- | ---: | ---: | ---: | ---: |
| [FastAPI SQLModel tutorial](https://github.com/fastapi/fastapi/blob/0.119.1/docs_src/sql_databases/tutorial001.py) | 1 | 1.053 ms | 1.112 ms | +5.63% |
| [Flaskr tutorial](https://github.com/pallets/flask/tree/3.1.2/examples/tutorial) | 1 | 0.377 ms | 0.466 ms | +23.71% |
| [Django database cache](https://github.com/django/django/blob/5.2.12/django/core/cache/backends/db.py#L55-L82) | 1 | 0.278 ms | 0.352 ms | +26.75% |
| Open WebUI 0.8.12 | 1 | 0.931 ms | 0.929 ms | −0.24% |
| Open WebUI 0.9.0 | 1 | 1.020 ms | 1.090 ms | +6.83% |
| Open WebUI 0.9.0 with ten children | 11 | 4.853 ms | 6.145 ms | +26.61% |
| Same fixture with local parent lookup change | 1 | 1.292 ms | 1.590 ms | +23.02% |

These are focused SQLite tests of code from four repositories. The FastAPI tutorial uses a temporary engine. Flaskr uses its tutorial routes. A small test view exercises Django's actual database cache. Django ran during other source scans. The WebUI fixture uses the upstream router and model with local dependencies. Only the last row changes its lookup logic. The harness compares JSON with sorted object keys for FastAPI and exact bytes elsewhere.

Run in an isolated test environment with curl, uv and internet access. These workloads execute third-party code.

```sh
python -m benchmarks.public --pairs 4 --requests 750 fastapi flaskr django-cache webui-before webui-after webui-fanout webui-batched
```

### PostgreSQL load and offline replay

The [scale report](docs/benchmarks/scale.json) includes every measured batch from the tuning, comparison and sustained runs. Across these versions, 707,200 local PostgreSQL 16 requests returned the expected values. All 353,600 traced calls matched their source with zero drops or connections left checked out. Each request exercised one small parameterized SELECT. The sustained trials used four control and four traced batches of 26,000 requests per concurrency level, a 12-connection pool and 5,200 rotating synthetic IDs.

| Concurrent tasks | Control p95 | Traced p95 | P95 change | Traced pool wait p95 | Traced requests/s |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 64 | 40.3 ms | 46.9 ms | +16.38% | 42.8 ms | 3,508 |
| 5,200 | 4,681.1 ms | 5,267.3 ms | +12.52% | 5,263.1 ms | 3,024 |

Both sustained runs exceeded the 10% tracing overhead target. At 5,200 tasks most latency came from waiting for a connection. In shorter 5,200-request trials, p95 overhead varied substantially and reached 51.98% at 64 tasks. A passing integrity check means the observed calls and results were accounted for. These measurements do not establish production capacity for a company of a particular size.

The generated corpus checked 100,000 source cases, including 33,464 eligible conversions, and one million synthetic trace events. A separate on-disk audit read one million synthetic executions in **5.98 s** across four files, with 103.4 MiB peak process memory. It flagged exactly 800,000 reads in requests above the threshold. Each shard contained 50,000 scopes with up to 1,000 interleaved. Neither synthetic test executes database queries.

```sh
python -m benchmarks.load --requests 26000 --users 5200 --repeats 4 --concurrency 64
python -m benchmarks.load --requests 26000 --users 5200 --repeats 4 --concurrency 5200
python -m benchmarks.corpus --sources 100000 --events 1000000 --workers 4
python -m benchmarks.replay
python -m pytest -q tests/unit/test_benchmark_evidence.py
```

The last command checks the published results offline. It compares the saved source hashes with the manifest and checks inventory consistency, recomputes summary metrics and checks the recorded HTTP and PostgreSQL outcomes.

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
