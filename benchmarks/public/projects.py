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

DJANGO_CACHE = "8ebce0cd54b4c2ca3c5d5f415eabb364f4671ccd1dfa520e9ecfdebea3d8cff2"
FASTAPI = "221c71f83a6be6296a6db2d2d14f5bf113aa3a59cb3f56bb27eed24e6613c8f0"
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


def install(root, *packages):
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
            "--no-deps",
            *packages,
        ],
        check=True,
        stdout=sys.stderr,
    )


def fetch(url, expected, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["curl", "-qfsSL", "--max-time", "90", url, "-o", path], check=True)
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise ValueError(f"Source hash mismatch for {url}")


def reuse_parent_ids(source):
    """Controlled comparison for one pinned router in a temporary directory only."""
    listing = "    folders = await Folders.get_folders_by_user_id(user.id, db=db)"
    lookup = "not await Folders.get_folder_by_id_and_user_id(folder.parent_id, user.id, db=db)"
    if source.count(listing) != 1 or source.count(lookup) != 1:
        raise ValueError("Unexpected upstream parent check")
    return source.replace(
        listing, listing + "\n    folder_ids = {folder.id for folder in folders}"
    ).replace(lookup, "folder.parent_id not in folder_ids")


@contextmanager
def prepare(name):
    modified = name == "webui-batched"
    if modified or name == "webui-fanout":
        name = "webui-after"
    if name == "template":
        with template() as backend:
            yield backend
        return
    with tempfile.TemporaryDirectory() as tmp:
        root = cwd = Path(tmp).resolve()
        if name == "fastapi":
            repo, revision, _ = TARGETS[name]
            fetch(
                f"https://raw.githubusercontent.com/{repo}/{revision}/docs_src/sql_databases/tutorial001.py",
                FASTAPI,
                root / "tutorial" / "tutorial001.py",
            )
            install(root, "sqlmodel==0.0.24")
        elif name == "django-cache":
            install(root, "django==5.2.12", "asgiref==3.9.1", "sqlparse==0.5.5")
            cache = root / "deps/django/core/cache/backends/db.py"
            if hashlib.sha256(cache.read_bytes()).hexdigest() != DJANGO_CACHE:
                raise ValueError("Django cache backend differs from the selected GitHub source")
        elif name == "flaskr":
            archive = root / "flask.tar.gz"
            fetch(
                "https://codeload.github.com/pallets/flask/tar.gz/refs/tags/3.1.2", FLASK, archive
            )
            with tarfile.open(archive) as source:
                source.extractall(root, filter="data")
            cwd = root / "flask-3.1.2/examples/tutorial"
            install(
                root,
                "flask==3.1.3",
                "werkzeug==3.1.9",
                "blinker==1.9.0",
                "click==8.5.1",
                "itsdangerous==2.2.0",
                "jinja2==3.1.6",
                "markupsafe==3.0.4",
            )
        else:
            repo, revision, folder = TARGETS[name]
            for part, expected in FOLDERS[name].items():
                fetch(
                    f"https://raw.githubusercontent.com/{repo}/{revision}/{folder}/{part}/folders.py",
                    expected,
                    root / "open_webui" / part / "folders.py",
                )
            if modified:
                path = root / "open_webui/routers/folders.py"
                path.write_text(reuse_parent_ids(path.read_text()))
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": os.pathsep.join(map(str, (PROJECT / "src", cwd, root / "deps"))),
        }
        yield cwd, sys.executable, env
