"""Opt-in integration against the FastAPI full-stack template 0.9.0."""

import hashlib
import os
import secrets
import subprocess
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path

REVISION = "e4022a9502a6b61c857e3cbdaddc69e7219c9d53"
ARCHIVE_HASH = "f7ab9220d25c804623677877d621d7c945ca7a78aaac31d66631b6ea759db23b"
PROJECT = Path(__file__).resolve().parents[2]


@contextmanager
def seeded_backend(backend: Path):
    from tests.lab import cluster

    python = backend / ".venv/bin/python"
    with cluster() as url:
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": os.pathsep.join([str(PROJECT / "src"), str(backend)]),
            "PROJECT_NAME": "Segretrace integration",
            "FIRST_SUPERUSER": "admin@example.com",
            "FIRST_SUPERUSER_PASSWORD": secrets.token_hex(16),
            "SECRET_KEY": secrets.token_hex(32),
            "POSTGRES_SERVER": url.host,
            "POSTGRES_PORT": str(url.port),
            "POSTGRES_USER": url.username,
            "POSTGRES_PASSWORD": url.password,
            "POSTGRES_DB": url.database,
            "ENVIRONMENT": "local",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for args in (
            ["-m", "alembic", "upgrade", "head"],
            ["-m", "app.initial_data"],
        ):
            subprocess.run([python, *args], env=env, cwd=backend, check=True)
        yield python, env


@contextmanager
def template():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        archive = root / "template.tar.gz"
        url = f"https://codeload.github.com/fastapi/full-stack-fastapi-template/tar.gz/{REVISION}"
        subprocess.run(["curl", "-qfsSL", "--max-time", "120", url, "-o", archive], check=True)
        if hashlib.sha256(archive.read_bytes()).hexdigest() != ARCHIVE_HASH:
            raise ValueError("Upstream archive hash changed")
        with tarfile.open(archive) as source:
            source.extractall(root, filter="data")
        backend = root / f"full-stack-fastapi-template-{REVISION}" / "backend"
        subprocess.run(
            ["uv", "--native-tls", "sync", "--frozen", "--python", "3.12"], check=True, cwd=backend
        )
        subprocess.run(
            ["uv", "--native-tls", "pip", "install", "libcst==1.9.0", "greenlet==3.5.6"],
            check=True,
            cwd=backend,
        )
        with seeded_backend(backend) as (python, env):
            yield backend, python, env


def main():
    with template() as (backend, python, env):
        subprocess.run(
            [python, PROJECT / "tests/integration/upstream_runner.py"],
            env=env,
            cwd=backend,
            check=True,
        )


if __name__ == "__main__":
    main()
