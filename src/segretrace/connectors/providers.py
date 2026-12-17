"""Normalize trace search responses into service-scoped database client spans."""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from .transport import Connection, ConnectorError
from .workload import db_operation


@dataclass
class Search:
    start: int
    end: int
    limit: int
    traces: int = 0

    def includes(self, ns):
        return self.start * 1_000_000_000 <= ns < self.end * 1_000_000_000


@dataclass(frozen=True)
class Span:
    backend: str
    operation: str
    duration_ns: int | None
    error: bool
    attributes: dict


def _attributes(items):
    attrs = {}
    for pair in items:
        key = pair["key"]
        if key in {
            "service.name",
            "db.system",
            "db.system.name",
            "db.operation",
            "db.operation.name",
            "code.file.path",
            "code.filepath",
            "code.lineno",
            "code.line.number",
            "segretrace.site_id",
            "segretrace.mode",
            "segretrace.lane",
        }:
            value = pair["value"]
            attrs[key] = value.get("stringValue", value.get("intValue"))
    return attrs


def _otlp(payload, service, window, traces):
    resources = payload.get("resourceSpans", payload.get("batches"))
    if not isinstance(resources, list):
        raise ConnectorError("Expected an OTLP trace response")
    for resource in resources:
        labels = _attributes(resource.get("resource", {}).get("attributes", []))
        scopes = resource.get("scopeSpans", resource.get("instrumentationLibrarySpans", []))
        for scope in scopes:
            for item in scope["spans"]:
                trace_id = item["traceId"]
                if trace_id not in traces and len(traces) >= window.limit:
                    continue
                traces.add(trace_id)
                if labels.get("service.name") != service:
                    continue
                if item.get("kind") not in (3, "SPAN_KIND_CLIENT"):
                    continue
                start = int(item["startTimeUnixNano"])
                if not window.includes(start):
                    continue
                attrs = _attributes(item.get("attributes", []))
                db = db_operation(attrs)
                if not db:
                    continue
                end = int(item.get("endTimeUnixNano", 0))
                duration = end - start if end >= start else None
                error = item.get("status", {}).get("code") in (2, "STATUS_CODE_ERROR")
                yield Span(*db, duration, error, attrs)


def _jaeger(get, service, window):
    def utc(seconds):
        return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")

    body = get(
        "api/v3/traces",
        **{
            "query.service_name": service,
            "query.start_time_min": utc(window.start),
            "query.start_time_max": utc(window.end),
            "query.search_depth": window.limit,
        },
    )
    try:
        envelopes = [json.loads(body)]
    except json.JSONDecodeError:
        envelopes = (json.loads(line) for line in body.splitlines() if line.strip())
    traces = set()
    if not body.strip():
        raise ConnectorError("Empty Jaeger response")
    for envelope in envelopes:
        if "error" in envelope:
            raise ConnectorError("Jaeger rejected the trace query")
        yield from _otlp(envelope["result"], service, window, traces)
    window.traces = len(traces)


def _tempo(get, service, window):
    search = json.loads(
        get(
            "api/search",
            q='{ resource.service.name = "' + service + '" }',
            start=window.start,
            end=window.end,
            limit=window.limit,
        )
    )
    if "traces" not in search and "metrics" not in search:
        raise ConnectorError("Unexpected Tempo search response")
    requested = set()
    for result in search.get("traces") or []:
        trace_id = result["traceID"]
        if not re.fullmatch("[0-9a-fA-F]{1,32}", trace_id) or not int(trace_id, 16):
            raise ConnectorError("Invalid Tempo trace ID")
        key = int(trace_id, 16)
        if key in requested:
            continue
        requested.add(key)
        payload = json.loads(get(f"api/v2/traces/{trace_id}"))
        if payload.get("status", 0) not in (0, "COMPLETE", "STATUS_COMPLETE"):
            raise ConnectorError("Tempo returned a partial trace. Narrow the search and retry.")
        yield from _otlp(payload["trace"], service, window, set())
        if len(requested) == window.limit:
            break
    window.traces = len(requested)


def _zipkin(get, service, window):
    service = service.lower()
    traces = json.loads(
        get(
            "api/v2/traces",
            serviceName=service,
            endTs=window.end * 1000,
            lookback=(window.end - window.start) * 1000,
            limit=window.limit,
        )
    )
    if not isinstance(traces, list):
        raise ConnectorError("Expected a Zipkin trace list")
    for trace in traces[: window.limit]:
        for item in trace:
            if (
                item.get("kind") != "CLIENT"
                or item.get("localEndpoint", {}).get("serviceName") != service
            ):
                continue
            if not window.includes(int(item["timestamp"]) * 1000):
                continue
            tags = item.get("tags", {})
            db = db_operation(tags)
            if not db:
                continue
            duration = int(item["duration"]) * 1000 if "duration" in item else None
            if duration is not None and duration < 0:
                raise ConnectorError("Invalid Zipkin duration")
            error = (
                tags.get("error") not in (None, "false") or tags.get("otel.status_code") == "ERROR"
            )
            yield Span(*db, duration, error, tags)
    window.traces = min(len(traces), window.limit)


PROVIDERS = {"jaeger": _jaeger, "tempo": _tempo, "zipkin": _zipkin}


def query(config: Connection, get, window):
    """Yield database spans and record the size of the provider's sample."""
    try:
        yield from PROVIDERS[config.provider](get, config.service, window)
    except ConnectorError:
        raise
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError, RecursionError):
        raise ConnectorError(f"Malformed {config.provider} trace response") from None
