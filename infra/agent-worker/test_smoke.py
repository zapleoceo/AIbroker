"""Exercise the worker's test tools without application config or databases."""

import aiosqlite
import pytest


@pytest.mark.asyncio
async def test_async_sqlite() -> None:
    async with (
        aiosqlite.connect(":memory:") as connection,
        connection.execute("SELECT 1") as cursor,
    ):
        assert await cursor.fetchone() == (1,)
