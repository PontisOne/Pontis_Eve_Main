"""Schema bootstrap coordination for the legacy application startup path."""

from collections.abc import Callable, Iterable
from typing import Any


async def ensure_schema(session_local: Callable[[], Any], text_factory: Callable[[str], Any], statements: Iterable[str]) -> None:
    async with session_local() as db:
        for statement in statements:
            await db.execute(text_factory(statement))
        await db.commit()
