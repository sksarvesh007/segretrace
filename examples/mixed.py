"""Small PostgreSQL workload. Run via the disposable lab in tests/integration/test_postgres.py."""

import asyncio
import os

from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, select
from sqlalchemy.ext.asyncio import create_async_engine

items = Table("items", MetaData(), Column("id", Integer, primary_key=True), Column("name", String))


async def inline(url):
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(select(items).order_by(items.c.id))
            return rows.all()
    finally:
        engine.dispose()


def worker(url):
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return conn.execute(select(items).order_by(items.c.id)).all()
    finally:
        engine.dispose()


async def native(url):
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(select(items).order_by(items.c.id))
            return rows.all()
    finally:
        await engine.dispose()


def unused(client):
    return client.execute(select(items))


async def main():
    url = os.environ["SEGRETRACE_LAB_URL"]
    expected = [(1, "Ada"), (2, "Lin")]
    assert await inline(url) == expected
    assert await asyncio.to_thread(worker, url) == expected
    assert await native(url) == expected


if __name__ == "__main__":
    asyncio.run(main())
