"""Exercise narrow, pinned ORM paths against disposable local SQLite databases."""

import argparse
import asyncio
import json
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from uuid import UUID

from sqlalchemy import ForeignKey, insert
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from segretrace import Scenario, stress


async def studies(checkout, temp, requests, concurrency):
    from optuna.storages import RDBStorage

    store = RDBStorage(f"sqlite:///{temp}/studies.db")

    async def empty():
        rows = await asyncio.to_thread(store.get_all_studies)
        if rows:
            raise ValueError("Expected a new storage")
        return len(rows)

    try:
        return await stress(
            checkout / "optuna/storages/_rdb",
            {"empty study list": Scenario(empty, max_sql=1)},
            requests=requests,
            concurrency=concurrency,
        )
    finally:
        store.engine.dispose()


async def crud(checkout, engine):
    from fastcrud import FastCRUD

    class Base(DeclarativeBase):
        pass

    class Parent(Base):
        __tablename__ = "parent"
        id: Mapped[int] = mapped_column(primary_key=True)
        children = relationship("Child", lazy="selectin")

    class Child(Base):
        __tablename__ = "child"
        id: Mapped[int] = mapped_column(primary_key=True)
        parent_id: Mapped[int] = mapped_column(ForeignKey("parent.id"))

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(insert(Parent), [{"id": 1}])
        await conn.execute(insert(Child), [{"id": i, "parent_id": 1} for i in range(100)])
    api = FastCRUD(Parent)

    async def exists():
        async with AsyncSession(engine) as session:
            if await api.exists(session, id=1) is not True:
                raise ValueError("Missing parent")
            return True

    return checkout / "fastcrud", {"existing parent": Scenario(exists, max_sql=1, max_orm_loads=0)}


async def admin(checkout, engine):
    from starlette.requests import Request
    from starlette_admin.contrib.sqla import ModelView
    from starlette_admin.types import RequestAction

    class Base(DeclarativeBase):
        pass

    class Entry(Base):
        __tablename__ = "entry"
        id: Mapped[int] = mapped_column(primary_key=True)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(insert(Entry), [{"id": 1}])
    view = ModelView(Entry)

    async def fetch(keys):
        async with AsyncSession(engine) as session:
            request = Request({"type": "http"})
            request.state.session = session
            request.state.action = RequestAction.LIST
            rows = await view.find_by_pks(request, keys)
            if [row.id for row in rows] != keys:
                raise ValueError("Unexpected entries")
            return len(rows)

    return checkout / "starlette_admin/contrib/sqla", {
        "empty selection": Scenario(lambda: fetch([]), max_sql=0),
        "one selection": Scenario(lambda: fetch([1]), max_sql=1),
    }


def job_package(checkout):
    # Skip application initialization. The jobs package and SQLModel code are unmodified.
    root = checkout / "src/backend/base"
    name = "langflow.services.database.models"
    for i in range(1, 5):
        parts = name.split(".")[:i]
        key = ".".join(parts)
        module = ModuleType(key)
        module.__path__ = [str(root.joinpath(*parts))]
        sys.modules[key] = module
    return root / "langflow/services/database/models/jobs"


async def jobs(checkout, engine):
    root = job_package(checkout)
    from langflow.services.database.models.jobs.crud import get_latest_jobs_by_asset_ids
    from langflow.services.database.models.jobs.model import Job, JobStatus
    from sqlmodel.ext.asyncio.session import AsyncSession as JobSession

    assets = [UUID(int=1), UUID(int=2)]
    epoch = datetime(2024, 1, 1, tzinfo=UTC)
    async with engine.begin() as conn:
        await conn.run_sync(Job.__table__.create)
        await conn.execute(
            insert(Job),
            [
                {
                    "job_id": UUID(int=i + 1),
                    "flow_id": UUID(int=1000),
                    "status": JobStatus.QUEUED,
                    "asset_id": assets[i % 2],
                    "created_timestamp": epoch + timedelta(seconds=i),
                }
                for i in range(200)
            ],
        )

    async def latest():
        async with JobSession(engine) as db:
            rows = await get_latest_jobs_by_asset_ids(db, assets)
            result = [rows[a].job_id.int for a in assets]
            if result != [199, 200] or len(rows) != 2:
                raise ValueError("Incorrect latest jobs")
            return result

    return root, {"latest jobs": Scenario(latest, max_sql=1, max_orm_loads=2)}


CASES = {"starletteadmin": admin, "fastcrud": crud, "langflow": jobs, "optuna": studies}


async def run(args):
    checkout = args.checkout.resolve(strict=True)
    sys.path.insert(0, str(checkout))
    with tempfile.TemporaryDirectory() as tmp:
        if args.target == "optuna":
            return await studies(checkout, tmp, args.requests, args.concurrency)
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/app.db")
        try:
            root, scenarios = await CASES[args.target](checkout, engine)
            return await stress(
                root, scenarios, requests=args.requests, concurrency=args.concurrency
            )
        finally:
            await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=list(CASES))
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--requests", type=int, default=80)
    parser.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args()
    report = asyncio.run(run(args))
    print(json.dumps(report.model_dump(mode="json"), sort_keys=True))
