"""Read-only transport for explicitly selected trace backends."""

import base64
import json
import os
import ssl
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

import httpx
from pydantic import Field, model_validator

from ..models import Record


class ConnectorError(ValueError):
    """Safe for the CLI. Never include headers, response bodies or request URLs."""


class Connection(Record):
    provider: Literal["jaeger", "tempo", "zipkin"]
    endpoint: str = Field(repr=False)
    service: str = Field(min_length=1, max_length=256, pattern=r"^[\w./:@-]+$")
    auth: Literal["none", "bearer", "basic", "api-key"] = "none"
    env_prefix: str = Field(default="SEGRETRACE", pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    tenant: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_.-]{1,150}$")
    ca_file: Path | None = None
    timeout: float = Field(default=10, gt=0, le=120)

    @model_validator(mode="after")
    def validate_target(self):
        try:
            url = httpx.URL(self.endpoint)
        except (httpx.InvalidURL, ValueError):
            raise ValueError("Invalid provider endpoint") from None
        if (
            not url.host
            or url.userinfo
            or "?" in self.endpoint
            or "#" in self.endpoint
            or "\\" in self.endpoint
            or any(c.isspace() for c in self.endpoint)
        ):
            raise ValueError("Provide a base URL without credentials, query or fragment")
        if url.scheme != "https" and not (
            url.scheme == "http" and url.host in {"localhost", "127.0.0.1", "::1"}
        ):
            raise ValueError("Use HTTPS for remote services or HTTP on loopback")
        if self.tenant and self.provider != "tempo":
            raise ValueError("Tenant selection is available for Tempo")
        return self

    def _headers(self):
        def secret(suffix):
            name = f"{self.env_prefix}_{suffix}"
            value = os.environ.get(name, "")
            if not value.strip() or not value.isprintable():
                raise ConnectorError(f"Missing or invalid {name}")
            return value

        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if self.auth == "basic":
            username = secret("USERNAME")
            if ":" in username:
                raise ConnectorError("Invalid Basic username")
            pair = f"{username}:{secret('PASSWORD')}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(pair).decode("ascii")
        elif self.auth == "bearer":
            headers["Authorization"] = "Bearer " + secret("TOKEN")
        elif self.auth == "api-key":
            headers["X-API-Key"] = secret("API_KEY")
        if self.tenant:
            headers["X-Scope-OrgID"] = self.tenant
        if any(not value.isascii() for value in headers.values()):
            raise ConnectorError("Invalid authentication header")
        return headers


@contextmanager
def reader(config: Connection):
    """Scope credentials and byte budgets to one immutable provider connection."""
    headers = config._headers()
    remaining = 64 * 1024 * 1024

    def get(path, **params):
        nonlocal remaining
        with client.stream("GET", path, params=params) as response:
            if response.status_code in (401, 403):
                raise ConnectorError(
                    f"Trace access denied (HTTP {response.status_code}). Check credentials and read permissions."
                )
            jaeger_empty = config.provider == "jaeger" and response.status_code == 404
            if response.status_code != 200 and not jaeger_empty:
                raise ConnectorError(f"Trace query failed (HTTP {response.status_code})")
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ConnectorError("Trace service ignored the uncompressed response request")
            body = bytearray()
            for chunk in response.iter_raw():
                remaining -= len(chunk)
                if remaining < 0 or len(body) + len(chunk) > 16 * 1024 * 1024:
                    raise ConnectorError("Trace response too large. Reduce the lookback or limit.")
                body.extend(chunk)
        if jaeger_empty:
            try:
                error = json.loads(body)
            except ValueError:
                error = None
            if error == {"error": {"httpCode": 404, "message": "No traces found"}}:
                return b'{"result":{"resourceSpans":[]}}'
            raise ConnectorError("Jaeger Query v3 endpoint unavailable (HTTP 404)")
        return body

    try:
        tls = ssl.create_default_context(cafile=config.ca_file)
        with httpx.Client(
            base_url=config.endpoint.rstrip("/") + "/",
            headers=headers,
            timeout=config.timeout,
            verify=tls,
            trust_env=False,
            follow_redirects=False,
        ) as client:
            yield get
    except httpx.TimeoutException:
        raise ConnectorError("Trace service timed out") from None
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        raise ConnectorError(
            "Could not query trace service. Check the endpoint and TLS settings."
        ) from None
