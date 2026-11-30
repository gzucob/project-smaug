"""Persist complete ticker sections and their source evidence in PostgreSQL."""

from typing import cast

from pydantic import TypeAdapter
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from smaug.analysis.domain.ticker_sections import DividendHistory, ShareholdingSection
from smaug.analysis.infrastructure.sqlalchemy_models import TickerSectionRow


class SqlTickerSectionRepository[Section]:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        section: str,
        adapter: TypeAdapter[Section],
    ) -> None:
        self._sessions = sessions
        self._section = section
        self._adapter = adapter

    async def get(self, ticker: str) -> Section | None:
        async with self._sessions() as session:
            row = await session.get(TickerSectionRow, (self._section, ticker))
        return self._adapter.validate_python(row.payload) if row is not None else None

    async def save(self, ticker: str, section: Section) -> bool:
        payload = cast(
            dict[str, object], self._adapter.dump_python(section, mode="json")
        )
        stmt = insert(TickerSectionRow).values(
            ticker=ticker, section=self._section, payload=payload
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[TickerSectionRow.section, TickerSectionRow.ticker],
            set_={"payload": stmt.excluded.payload},
            where=TickerSectionRow.payload.is_distinct_from(stmt.excluded.payload),
        )
        async with self._sessions() as session:
            result = await session.scalar(stmt.returning(TickerSectionRow.ticker))
            await session.commit()
        return result is not None


def dividend_histories(
    sessions: async_sessionmaker[AsyncSession],
) -> SqlTickerSectionRepository[DividendHistory]:
    return SqlTickerSectionRepository(
        sessions, "dividends", TypeAdapter(DividendHistory)
    )


def shareholder_positions(
    sessions: async_sessionmaker[AsyncSession],
) -> SqlTickerSectionRepository[ShareholdingSection]:
    return SqlTickerSectionRepository(
        sessions, "shareholders", TypeAdapter(ShareholdingSection)
    )
