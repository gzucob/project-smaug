"""Verify that the UI token follows published PostgreSQL changes."""

from typing import cast
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smaug.shared.ui_revision import UiRevisionReader


async def test_revision_changes_after_a_postgresql_publication() -> None:
    session = MagicMock()
    session.scalar = AsyncMock(return_value=1)
    sessions = MagicMock()
    sessions.return_value.__aenter__ = AsyncMock(return_value=session)
    reader = UiRevisionReader(cast("async_sessionmaker[AsyncSession]", sessions))

    original = await reader.latest()
    assert len(original) == 64
    assert await reader.latest() == original
    session.scalar.return_value = 2
    assert await reader.latest() != original
