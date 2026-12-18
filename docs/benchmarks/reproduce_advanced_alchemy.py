"""Exercise the query repository pagination regression against temporary PostgreSQL 16."""

import asyncio

from advanced_alchemy.repository import (
    SQLAlchemyAsyncQueryRepository,
    SQLAlchemySyncQueryRepository,
)
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from tests.lab import cluster

CASES = ((1, 1, [2]), (0, 0, []), (1, 5, []))


class Base(DeclarativeBase):
    pass


class Item(Base):
    __tablename__ = "page_items"
    id: Mapped[int] = mapped_column(primary_key=True)


def query(limit, offset):
    return select(Item).where(Item.id <= 3).order_by(Item.id).limit(limit).offset(offset)


def verify(count, page, expected):
    rows, total = page
    if count != 3 or total != 3 or [item.id for item in rows] != expected:
        raise AssertionError("Unexpected filtered total or page")


def sync_cases(url):
    engine = create_engine(url)
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            session.add_all(Item(id=i) for i in range(1, 5))
            session.commit()
            repo = SQLAlchemySyncQueryRepository(session=session)
            for limit, offset, expected in CASES:
                statement = query(limit, offset)
                count = repo.count(statement)
                page = repo.get_many_and_count(statement, count_with_window_function=False)
                verify(count, page, expected)
                print("sync", limit, offset, expected, count)
    finally:
        engine.dispose()


async def async_cases(url):
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session:
            repo = SQLAlchemyAsyncQueryRepository(session=session)
            for limit, offset, expected in CASES:
                statement = query(limit, offset)
                count = await repo.count(statement)
                page = await repo.get_many_and_count(statement, count_with_window_function=False)
                verify(count, page, expected)
                print("async", limit, offset, expected, count)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    with cluster() as url:
        sync_cases(url)
        asyncio.run(async_cases(url))
