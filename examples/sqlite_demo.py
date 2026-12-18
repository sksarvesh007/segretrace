"""A deliberately blocking read and the same read offloaded to a worker."""

import asyncio

from sqlalchemy import create_engine, text


def read_value():
    engine = create_engine("sqlite://")
    try:
        with engine.connect() as connection:
            return connection.execute(text("SELECT 42")).scalar_one()
    finally:
        engine.dispose()


async def main():
    inline = read_value()
    worker = await asyncio.to_thread(read_value)
    print(f"Inline result {inline}, worker result {worker}")


if __name__ == "__main__":
    asyncio.run(main())
