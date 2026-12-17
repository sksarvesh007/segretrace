"""Private PostgreSQL 16 cluster for integration tests. Never uses an existing server."""

import os
import secrets
import shutil
import socket
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

import psycopg
from sqlalchemy import URL


def binaries():
    locations = [
        Path("/opt/homebrew/opt/postgresql@16/bin"),
        Path("/usr/lib/postgresql/16/bin"),
        Path("/usr/local/opt/postgresql@16/bin"),
    ]
    if shutil.which("pg_config"):
        locations.append(
            Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())
        )
    if "PG_BIN" in os.environ:
        locations = [Path(os.environ["PG_BIN"])]
    for directory in locations:
        postgres = directory / "postgres"
        if postgres.exists() and " 16." in subprocess.check_output(
            [postgres, "--version"], text=True
        ):
            return directory
    raise FileNotFoundError("Set PG_BIN to the PostgreSQL 16 bin directory")


@contextmanager
def cluster():
    pg = binaries()
    with tempfile.TemporaryDirectory(prefix="sg-", dir="/tmp") as lab:
        root = Path(lab)
        data = root / "data"
        password = secrets.token_hex(16)
        pwfile = root / "password"
        pwfile.write_text(password)
        subprocess.run(
            [
                pg / "initdb",
                "-D",
                data,
                "--locale=C",
                "-E",
                "UTF8",
                "-U",
                "postgres",
                "--auth-local=trust",
                "--auth-host=scram-sha-256",
                "--pwfile",
                pwfile,
            ],
            stdout=subprocess.DEVNULL,
            check=True,
        )
        pwfile.unlink()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        control = [pg / "pg_ctl", "-D", data, "-w"]
        try:
            subprocess.run(
                [
                    *control,
                    "-l",
                    root / "log",
                    "-o",
                    f"-h 127.0.0.1 -p {port} -k {root} -c shared_preload_libraries=pg_stat_statements",
                    "start",
                ],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            yield URL.create(
                "postgresql+psycopg", "postgres", password, "127.0.0.1", port, "postgres"
            )
        finally:
            if (data / "postmaster.pid").exists():
                subprocess.run(
                    [*control, "stop", "-m", "fast"], check=True, stdout=subprocess.DEVNULL
                )


def connect(url, **kwargs):
    return psycopg.connect(
        host=url.host,
        port=url.port,
        dbname=url.database,
        user=url.username,
        password=url.password,
        **kwargs,
    )


def seed(url, name):
    with connect(url, autocommit=True) as conn:
        conn.execute(psycopg.sql.SQL("CREATE DATABASE {}").format(psycopg.sql.Identifier(name)))
    target = url.set(database=name)
    with connect(target) as conn:
        conn.execute("CREATE EXTENSION pg_stat_statements")
        conn.execute("CREATE TABLE items(id integer PRIMARY KEY, name varchar NOT NULL)")
        conn.execute("INSERT INTO items VALUES (2, 'Lin'), (1, 'Ada')")
    return target
