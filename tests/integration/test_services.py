"""Exercise authenticated trace reads over real loopback HTTP connections."""

import base64
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import ValidationError

from segretrace import Connection, ConnectorError, Plan, connect, scan
from segretrace.cli import main


@pytest.fixture
def server():
    calls = []
    responses = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            request = urlsplit(self.path)
            calls.append((request.path, parse_qs(request.query), self.headers))
            status, body = responses.pop(0)
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/secret-redirect")
            self.end_headers()
            self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = Thread(target=http.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}/gateway", calls, responses
        finally:
            http.shutdown()
            thread.join()


def attributes(**values):
    return [{"key": key, "value": {"stringValue": value}} for key, value in values.items()]


def otlp(service="orders", **changes):
    span = {
        "traceId": "ab",
        "kind": "SPAN_KIND_CLIENT",
        "startTimeUnixNano": "105000000000",
        "endTimeUnixNano": "105002000000",
        "status": {"code": "STATUS_CODE_ERROR"},
        "attributes": attributes(
            **{
                "db.system.name": "postgresql",
                "db.operation.name": "select",
                "db.query.text": "secret-sql",
                "code.file.path": "/srv/app.py",
                "code.line.number": "1",
            }
        ),
    }
    span.update(changes)
    return {
        "resource": {"attributes": attributes(**{"service.name": service})},
        "scopeSpans": [{"spans": [span]}],
    }


def test_jaeger_authenticated_cli_and_privacy(server, tmp_path, monkeypatch, capsys):
    url, calls, responses = server
    monkeypatch.setenv("TEAM_TOKEN", "secret-token")
    (tmp_path / "app.py").write_text("conn.execute(stmt)\n")
    output = tmp_path / "report.json"
    result = {
        "resourceSpans": [
            otlp(),
            otlp(service="inventory"),
            otlp(kind=2),
            otlp(startTimeUnixNano="110000000000"),
            otlp(startTimeUnixNano="99000000000"),
            otlp(attributes=attributes(**{"http.method": "GET"})),
        ]
    }
    responses.append((200, {"result": result}))
    assert (
        main(
            [
                "connect",
                "jaeger",
                "--endpoint",
                url,
                "--service",
                "orders",
                "--auth",
                "bearer",
                "--env-prefix",
                "TEAM",
                "--lookback",
                "10",
                "--end",
                "110",
                "--root",
                str(tmp_path),
                "--json",
                "-o",
                str(output),
            ]
        )
        == 0
    )
    path, params, headers = calls[0]
    assert path == "/gateway/api/v3/traces" and headers["Authorization"] == "Bearer secret-token"
    assert params == {
        "query.service_name": ["orders"],
        "query.search_depth": ["50"],
        "query.start_time_min": ["1970-01-01T00:01:40Z"],
        "query.start_time_max": ["1970-01-01T00:01:50Z"],
    }
    saved = output.read_text()
    assert saved == capsys.readouterr().out and output.stat().st_mode & 0o077 == 0
    assert "secret" not in saved and "/srv/" not in saved and url not in saved
    (row,) = json.loads(saved)["groups"]
    assert row["site"]["path"] == "app.py" and row["match"] == "location"
    assert row["calls"] == row["errors"] == 1 and row["elapsed_ns"] == 2_000_000
    assert row["mode"] == row["lane"] == "unknown"
    with pytest.raises(ValidationError):
        Plan.model_validate_json(saved)


def test_tempo_tenant_and_basic_auth_on_search_and_fetch(server, monkeypatch):
    url, calls, responses = server
    monkeypatch.setenv("SEGRETRACE_USERNAME", "account")
    monkeypatch.setenv("SEGRETRACE_PASSWORD", "secret-pass")
    responses.extend(
        [
            (200, {"traces": [{"traceID": "ab"}, {"traceID": "00AB"}]}),
            (200, {"trace": {"resourceSpans": [otlp()]}}),
        ]
    )
    config = Connection(
        provider="tempo", endpoint=url, service="orders", tenant="team-a", auth="basic"
    )
    report = connect(config, end=110, lookback=10, limit=2)
    assert report.traces == report.database_spans == report.unmatched == 1
    assert len(calls) == 2
    assert calls[0][0] == "/gateway/api/search"
    assert calls[0][1] == {
        "q": ['{ resource.service.name = "orders" }'],
        "start": ["100"],
        "end": ["110"],
        "limit": ["2"],
    }
    assert calls[1][0] == "/gateway/api/v2/traces/ab"
    for _, _, headers in calls:
        assert headers["X-Scope-OrgID"] == "team-a"
        assert (
            headers["Authorization"] == "Basic " + base64.b64encode(b"account:secret-pass").decode()
        )
    assert "secret-pass" not in repr(config) + report.json_line()


def test_zipkin_key_scope_and_time_units(server, monkeypatch, tmp_path):
    url, calls, responses = server
    monkeypatch.setenv("SEGRETRACE_API_KEY", "secret-key")
    (tmp_path / "app.py").write_text("conn.execute(stmt)\n")
    (site,) = scan(tmp_path).sites
    span = {
        "kind": "CLIENT",
        "localEndpoint": {"serviceName": "orders"},
        "timestamp": 100_000_000,
        "duration": 2000,
        "tags": {
            "db.system": "mysql",
            "db.operation": "UPDATE",
            "segretrace.site_id": site.id,
            "segretrace.mode": "sync",
            "segretrace.lane": "loop",
            "db.statement": "secret-sql",
        },
    }
    responses.append(
        (
            200,
            [
                [
                    span,
                    {**span, "kind": "SERVER"},
                    {**span, "localEndpoint": {"serviceName": "other"}},
                    {**span, "timestamp": 110_000_000},
                ],
                [span],
            ],
        )
    )
    config = Connection(provider="zipkin", endpoint=url, service="orders", auth="api-key")
    report = connect(config, root=tmp_path, end=110, lookback=10, limit=1)
    assert calls[0][0] == "/gateway/api/v2/traces"
    assert calls[0][1] == {
        "serviceName": ["orders"],
        "endTs": ["110000"],
        "lookback": ["10000"],
        "limit": ["1"],
    }
    assert calls[0][2]["X-API-Key"] == "secret-key"
    (row,) = report.groups
    assert row.site == site and row.match == "site_id" and row.mode == "sync" and row.lane == "loop"
    assert row.calls == 1 and row.elapsed_ns == 2_000_000 and report.limit_reached
    assert row.backend == "mysql" and row.operation == "UPDATE"
    assert "secret" not in report.json_line()


@pytest.mark.parametrize(
    "status,body",
    [
        (401, b"secret-token"),
        (403, b"secret-token"),
        (500, b"secret-token"),
        (302, b"secret-token"),
        (200, b"not json secret-token"),
        (200, {"error": "secret-token"}),
        (200, {"result": {"resourceSpans": "secret-token"}}),
        (404, b"secret-token"),
    ],
)
def test_failure_safe_and_no_redirect(server, monkeypatch, capsys, tmp_path, status, body):
    url, calls, responses = server
    monkeypatch.setenv("SEGRETRACE_TOKEN", "secret-token")
    responses.append((status, body))
    output = tmp_path / "result.json"
    with pytest.raises(SystemExit) as failure:
        main(
            [
                "connect",
                "jaeger",
                "--endpoint",
                url,
                "--service",
                "orders",
                "--auth",
                "bearer",
                "--check",
                "-o",
                str(output),
            ]
        )
    assert failure.value.code == 2 and len(calls) == 1 and not output.exists()
    stdout, stderr = capsys.readouterr()
    assert "secret-token" not in stdout + stderr and url not in stderr


def test_tempo_rejects_untrusted_path_and_partial_data(server):
    url, calls, responses = server
    responses.extend(
        [
            (200, {"traces": [{"traceID": "../../secret"}]}),
            (200, {"traces": [{"traceID": "ab"}]}),
            (200, {"status": "PARTIAL"}),
        ]
    )
    config = Connection(provider="tempo", endpoint=url, service="orders")
    with pytest.raises(ConnectorError, match="Invalid Tempo"):
        connect(config)
    with pytest.raises(ConnectorError, match="partial"):
        connect(config)
    assert len(calls) == 3


def test_check_empty_jaeger(server, capsys):
    url, calls, responses = server
    responses.append((404, {"error": {"httpCode": 404, "message": "No traces found"}}))
    main(["connect", "jaeger", "--endpoint", url, "--service", "orders", "--check"])
    assert calls[0][1]["query.search_depth"] == ["1"]
    assert "0 traces" in capsys.readouterr().out


def test_missing_or_invalid_credentials(server, monkeypatch):
    url, calls, _ = server
    config = Connection(provider="tempo", endpoint=url, service="orders", auth="bearer")
    monkeypatch.delenv("SEGRETRACE_TOKEN", raising=False)
    with pytest.raises(ConnectorError, match="SEGRETRACE_TOKEN"):
        connect(config)
    monkeypatch.setenv("SEGRETRACE_TOKEN", "token\nother-header")
    with pytest.raises(ConnectorError):
        connect(config)
    assert not calls


@pytest.mark.parametrize(
    "url",
    [
        "http://remote.invalid",
        "https://user:secret@localhost",
        "https://localhost?token=secret",
        "https://localhost/#secret",
        "file:///tmp/abc",
        "https://localhost\\@other.invalid",
    ],
)
def test_reject_unsafe_config(url):
    with pytest.raises(ValidationError) as exc:
        Connection(provider="tempo", endpoint=url, service="orders")
    assert "secret" not in str(exc.value)


def test_ambiguous_and_stale_source_hints(server, tmp_path):
    url, _, responses = server
    (tmp_path / "app.py").write_text("c.execute(a); c.execute(b)\nc.execute(c)\n")
    stale = otlp(
        attributes=attributes(
            **{
                "db.system": "postgresql",
                "segretrace.site_id": "old",
                "code.filepath": "app.py",
                "code.lineno": "2",
                "segretrace.lane": "not-a-lane",
            }
        )
    )
    payload = b"\n".join(
        json.dumps({"result": {"resourceSpans": [span]}}).encode() for span in (otlp(), stale)
    )
    responses.append((200, payload))
    config = Connection(provider="jaeger", endpoint=url, service="orders")
    report = connect(config, root=tmp_path, end=110, lookback=10)
    assert report.database_spans == report.unmatched == 2
    assert all(group.site is None and group.lane == "unknown" for group in report.groups)


def test_oversize_payload(server):
    url, _, responses = server
    responses.append((200, b" " * (16 * 1024 * 1024 + 1)))
    with pytest.raises(ConnectorError, match="too large"):
        connect(Connection(provider="zipkin", endpoint=url, service="orders"))
