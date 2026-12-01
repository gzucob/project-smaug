"""Read a small change token for persisted data displayed by the UI."""

import hashlib

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


class UiRevisionReader:
    """Identify the committed PostgreSQL state displayed by the UI."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
    ) -> None:
        self._sessions = sessions

    async def latest(self) -> str:
        async with self._sessions() as session:
            generation = await session.scalar(
                text("SELECT generation FROM ui_data_revision WHERE id = 1")
            )
        return hashlib.sha256(str(generation).encode()).hexdigest()
