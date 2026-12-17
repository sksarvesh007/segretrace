import asyncio
import json
from pathlib import Path

from sqladmin.forms import get_model_form
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from tests.test_forms.test_forms import Address, Base, User

from segretrace import capture, plan


async def main():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
        await c.execute(
            User.__table__.insert(),
            [{"id": n, "email": f"u{n}@example.org", "verified": True} for n in range(1, 1001)],
        )
    session = async_sessionmaker(engine)
    root = Path.cwd() / "sqladmin"
    for case, args in [
        ("provided", {"data": [("1", "Custom")]}),
        ("empty", {"data": []}),
        ("omitted", {}),
    ]:
        with capture(root) as log:
            form = await get_model_form(
                model=Address,
                session_maker=session,
                only=["user"],
                form_args={"user": {"allow_blank": False, **args}},
            )
        report = plan(root, log)
        choices = list(form().user.iter_choices())
        if "data" in args:
            assert [(x[0], x[1]) for x in choices] == args["data"]
        else:
            assert len(choices) == 1000
        print(
            json.dumps(
                {
                    "case": case,
                    "choices": len(choices),
                    "sql": log.recorded,
                    "unmatched": report.unmatched,
                    "dropped": report.dropped,
                    "sites": [
                        [f.site.path, f.site.function, f.site.span[0]]
                        for f in report.findings
                        if f.observations
                    ],
                }
            )
        )
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
