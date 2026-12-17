"""Prepare isolated environments for checksum-verified upstream applications."""

import hashlib
import os
import subprocess
import sys
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path

from tests.integration.upstream import PROJECT, template

from .scan import TARGETS

FLASK = "ccd76c6c3a3bb5186393fbf4e2e31b2fcace53cb0c2cfed7015e13f23cf09359"
FOLDERS = {
    "webui-before": {
        "models": "3ae62a515fc014126902b8c535806121baa37b54dbcd45dd9eb964c15f904207",
        "routers": "fbea7d1f2c75c53f55035b0cdaae91ab71c84a3e04640298a1fcb02927a74cc0",
    },
    "webui-after": {
        "models": "73a394423a0dbb3f18c94b1f96c164c8d1f03a96fdd9e4b0067de0169f13ffc9",
        "routers": "bf24635f2c5b9bfd28f5b1fc61e2ffc5a9c8ed7267c438471b979d1892a071db",
    },
}


def fetch(url, expected, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["curl", "-qfsSL", "--max-time", "90", url, "-o", path], check=True)
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError(f"Source hash mismatch for {url}")


@contextmanager
def prepare(name):
    if name == "template":
        with template() as backend:
            yield backend
        return
    with tempfile.TemporaryDirectory() as tmp:
        root = cwd = Path(tmp).resolve()
        if name == "flaskr":
            archive = root / "flask.tar.gz"
            fetch(
                "https://codeload.github.com/pallets/flask/tar.gz/refs/tags/3.1.2", FLASK, archive
            )
            with tarfile.open(archive) as source:
                source.extractall(root, filter="data")
            cwd = root / "flask-3.1.2/examples/tutorial"
            subprocess.run(
                [
                    "uv",
                    "--native-tls",
                    "pip",
                    "install",
                    "--target",
                    root / "deps",
                    "--python",
                    sys.executable,
                    "--only-binary",
                    ":all:",
                    "flask==3.1.3",
                    "werkzeug==3.1.9",
                    "blinker==1.9.0",
                    "click==8.5.1",
                    "itsdangerous==2.2.0",
                    "jinja2==3.1.6",
                    "markupsafe==3.0.4",
                ],
                check=True,
                stdout=sys.stderr,
            )
        else:
            repo, revision, folder = TARGETS[name]
            for part, expected in FOLDERS[name].items():
                fetch(
                    f"https://raw.githubusercontent.com/{repo}/{revision}/{folder}/{part}/folders.py",
                    expected,
                    root / "open_webui" / part / "folders.py",
                )
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": os.pathsep.join(map(str, (PROJECT / "src", cwd, root / "deps"))),
        }
        yield cwd, sys.executable, env
