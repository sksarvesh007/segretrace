"""Isolated public app fixtures. Run only inside a fresh benchmark worker."""

import os
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import JSON, create_engine
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import Session, declarative_base


@contextmanager
def items(tmp):
    from app.core.config import settings
    from app.core.db import engine
    from app.main import app
    from tests.utils.utils import get_superuser_token_headers

    assert engine.url.host == "127.0.0.1" and engine.url.port == int(os.environ["POSTGRES_PORT"])
    assert engine.url.database == os.environ["POSTGRES_DB"]
    endpoint = f"{settings.API_V1_STR}/items/"
    with TestClient(app) as client:
        headers = get_superuser_token_headers(client)
        if client.get(endpoint, headers=headers).json()["count"] == 0:
            result = client.post(endpoint, headers=headers, json={"title": "Benchmark"})
            result.raise_for_status()

        def request():
            return client.get(endpoint, headers=headers)

        def validate(response):
            body = response.json()
            assert body["count"] == len(body["data"]) == 1
            assert body["data"][0]["title"] == "Benchmark"
            return response.content

        yield Path("app"), request, validate


@contextmanager
def blog(tmp):
    from flaskr import create_app, db

    app = create_app({"TESTING": True, "DATABASE": str(tmp / "blog.db")})
    with app.app_context():
        db.init_db()
        db.get_db().executescript(Path("tests/data.sql").read_text())
    client = app.test_client()

    def validate(response):
        assert b"test title" in response.data and b"by test on 2018-01-01" in response.data
        return response.data

    yield Path("flaskr"), lambda: client.get("/"), validate


def instrument_blog(log):
    # The blog index uses only execute and fetchall. Flask still owns cleanup.
    from flaskr import blog, db

    blog.get_db = lambda: log.driver(db.get_db())


def dependency(name, **symbols):
    module = ModuleType(name)
    vars(module).update(symbols)
    sys.modules[name] = module


@contextmanager
def folders(tmp, asynchronous):
    """Import the pinned router and model unchanged. Supply their local app dependencies."""
    base = declarative_base()
    url = f"sqlite:///{tmp}/folders.db"
    sync_engine = create_engine(url)
    async_engine = (
        create_async_engine(f"sqlite+aiosqlite:///{tmp}/folders.db") if asynchronous else None
    )

    def session():
        with Session(sync_engine) as db:
            yield db

    async def async_session():
        async with AsyncSession(async_engine) as db:
            yield db

    async def user():
        return SimpleNamespace(id="test", role="admin")

    def unused(*args, **kwargs):
        raise AssertionError("An unrelated service was invoked")

    dependency(
        "open_webui.internal.db",
        Base=base,
        JSONField=JSON,
        get_db=unused,
        get_session=session,
        get_async_session=async_session,
        get_db_context=nullcontext,
        get_async_db_context=nullcontext,
    )
    dependency("open_webui.models.chats", Chats=None)
    dependency("open_webui.models.files", Files=None)
    dependency("open_webui.models.knowledge", Knowledges=None)
    dependency("open_webui.config", UPLOAD_DIR=None)
    dependency("open_webui.constants", ERROR_MESSAGES=None)
    dependency("open_webui.utils.auth", get_admin_user=unused, get_verified_user=user)
    dependency("open_webui.utils.access_control", has_permission=unused)
    from open_webui.models.folders import Folder
    from open_webui.routers.folders import router

    base.metadata.create_all(sync_engine)
    with Session(sync_engine) as db:
        db.add(Folder(id="one", user_id="test", name="Benchmark", created_at=1, updated_at=1))
        db.commit()
    app = FastAPI()
    app.state.config = SimpleNamespace(ENABLE_FOLDERS=True)
    app.include_router(router)

    def validate(response):
        rows = response.json()
        assert len(rows) == 1 and rows[0]["id"] == "one" and rows[0]["name"] == "Benchmark"
        return response.content

    with TestClient(app) as client:
        try:
            yield Path("open_webui"), lambda: client.get("/"), validate
        finally:
            if async_engine:
                client.portal.call(async_engine.dispose)
            sync_engine.dispose()


APPS = {
    "template": items,
    "flaskr": blog,
    "webui-before": lambda tmp: folders(tmp, False),
    "webui-after": lambda tmp: folders(tmp, True),
}
