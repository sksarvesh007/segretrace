"""Run the same local read through three FastAPI endpoints, without a network server."""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from segretrace import Scenario


@asynccontextmanager
async def suite():
    app = FastAPI()
    engine = create_engine("sqlite://", poolclass=NullPool)
    native = create_async_engine("sqlite+aiosqlite://", poolclass=NullPool)

    def read_value():
        with engine.connect() as connection:
            return connection.execute(text("SELECT 42")).scalar_one()

    @app.get("/inline")
    async def inline():
        return read_value()

    @app.get("/worker")
    async def worker():
        return await asyncio.to_thread(read_value)

    @app.get("/native")
    async def async_read():
        async with native.connect() as connection:
            result = await connection.execute(text("SELECT 42"))
            return result.scalar_one()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://local") as client:

            async def fetch(path):
                response = await client.get(path)
                response.raise_for_status()
                value = response.json()
                if value != 42:
                    raise ValueError("Unexpected result")
                return value

            yield {
                f"GET {path}": Scenario(lambda p=path: fetch(p), max_sql=1)
                for path in ("/inline", "/worker", "/native")
            }
    finally:
        engine.dispose()
        await native.dispose()
