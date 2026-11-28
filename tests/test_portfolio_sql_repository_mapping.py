"""Portfolio rows preserve persisted timestamps and idempotent favorite changes."""

import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from smaug.portfolio.domain.entities import PortfolioTicker
from smaug.portfolio.infrastructure.sql_repository import (
    SqlAlchemyPortfolioRepository,
    _to_entity,
    _to_row,
)
from smaug.portfolio.infrastructure.sqlalchemy_models import PortfolioTickerRow


def test_a_portfolio_ticker_round_trips_through_the_row() -> None:
    entity = PortfolioTicker(ticker="PETR4", added_at=datetime(2026, 8, 4, tzinfo=UTC))

    row = _to_row(entity)
    assert row.ticker == "PETR4"
    assert row.added_at == datetime(2026, 8, 4, tzinfo=UTC)

    assert _to_entity(row) == entity


@pytest.mark.skipif(
    not os.environ.get("SMAUG_TEST_POSTGRES_URI"),
    reason="Set SMAUG_TEST_POSTGRES_URI to test the portfolio upsert and deletion",
)
async def test_postgres_preserves_first_favorite_and_removes_one_ticker() -> None:
    schema = f"portfolio_favorites_{uuid4().hex}"
    engine = create_async_engine(os.environ["SMAUG_TEST_POSTGRES_URI"])
    scoped = engine.execution_options(schema_translate_map={None: schema})
    try:
        async with scoped.begin() as connection:
            await connection.execute(CreateSchema(schema))
            await connection.run_sync(PortfolioTickerRow.__table__.create)

        repository = SqlAlchemyPortfolioRepository(async_sessionmaker(scoped))
        assert await repository.list() == []
        first = await repository.add("PETR4")
        second = await repository.add("BBAS3")
        assert await repository.add("PETR4") == first
        assert await repository.list() == [first, second]

        await repository.remove("PETR4")
        await repository.remove("PETR4")
        assert await repository.list() == [second]
    finally:
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    DropSchema(schema, cascade=True, if_exists=True)
                )
        finally:
            await engine.dispose()
