"""Verify persisted ticker details through the FastAPI read routes."""

import os
from dataclasses import replace
from datetime import date
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from smaug.analysis.domain.dividends import CashEvent
from smaug.analysis.domain.shareholding import (
    ShareholderClassPosition,
    ShareholderPosition,
    ShareholdingSnapshot,
)
from smaug.analysis.domain.ticker_sections import (
    DividendHistory,
    DividendHistorySource,
    DividendPayment,
    ShareholdingSection,
)
from smaug.analysis.infrastructure.sql_ticker_sections import (
    dividend_histories,
    shareholder_positions,
)
from smaug.analysis.infrastructure.sqlalchemy_models import TickerSectionRow
from smaug.entrypoints import api


@pytest.mark.skipif(
    not os.environ.get("SMAUG_TEST_POSTGRES_URI"),
    reason="Set SMAUG_TEST_POSTGRES_URI to test saved ticker sections",
)
async def test_ticker_sections_are_served_from_postgres_without_the_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = f"sections_{uuid4().hex}"
    engine = create_async_engine(
        os.environ["SMAUG_TEST_POSTGRES_URI"],
        connect_args={"server_settings": {"search_path": schema}},
    )
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f"CREATE SCHEMA {schema}"))
            await connection.run_sync(TickerSectionRow.__table__.create)
        repository = dividend_histories(async_sessionmaker(engine))
        history = DividendHistory(
            "available",
            None,
            (
                DividendPayment(
                    CashEvent(
                        date(2024, 4, 16),
                        amount_per_share=Decimal("0.000006"),
                        last_with_right=date(2024, 4, 15),
                        approval_date=date(2024, 3, 1),
                        event_type="DIVIDENDO",
                        share_class="PN",
                    ),
                    (date(2024, 5, 29),),
                ),
            ),
            "PN",
            "9512",
            DividendHistorySource(("cash-row",), "listing-row", "validation-row"),
        )
        assert await repository.save("PETR4", history)
        assert not await repository.save("PETR4", history)
        assert await repository.get("PETR4") == history
        monkeypatch.setattr(api, "_dividends", repository)
        shareholders = shareholder_positions(async_sessionmaker(engine))
        position = ShareholderPosition(
            shareholder_id="holder",
            name="Test holder",
            shareholder_type="company",
            related_shareholder_id=None,
            is_controller=True,
            ordinary_shares=Decimal("250"),
            ordinary_percent=Decimal("50.50"),
            preferred_shares=None,
            preferred_percent=None,
            total_shares=Decimal("250"),
            total_percent=Decimal("25.25"),
            last_change_date=date(2023, 12, 1),
            class_positions=(ShareholderClassPosition("ON", Decimal("250"), None),),
        )
        section = ShareholdingSection(
            "available",
            None,
            ShareholdingSnapshot(
                date(2024, 3, 1),
                2,
                "cvm-document",
                2024,
                "fre-artifact",
                (
                    position,
                    replace(position, name="Related", related_shareholder_id="1"),
                ),
            ),
            "9512",
        )
        assert await shareholders.save("PETR4", section)
        assert await shareholders.get("PETR4") == section
        monkeypatch.setattr(api, "_shareholders", shareholders)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api.app), base_url="http://test"
        ) as client:
            response = await client.get("/dividends/petr4/history")
            holders = await client.get("/shareholders/petr4/position")
        assert response.status_code == 200
        assert response.json() == {
            "ticker": "PETR4",
            "coverage": "available",
            "reason": None,
            "events": [
                {
                    "event_type": "DIVIDENDO",
                    "share_class": "PN",
                    "effective_date": "2024-04-16",
                    "last_with_right": "2024-04-15",
                    "approval_date": "2024-03-01",
                    "amount_per_share": "0.000006",
                    "payment_dates": ["2024-05-29"],
                }
            ],
        }
        assert holders.status_code == 200
        assert holders.json() == {
            "ticker": "PETR4",
            "coverage": "available",
            "reason": None,
            "reference_date": "2024-03-01",
            "version": 2,
            "archive_year": 2024,
            "positions": [
                {
                    "name": "Test holder",
                    "shareholder_type": "company",
                    "is_controller": True,
                    "ordinary_shares": "250",
                    "ordinary_percent": "50.50",
                    "preferred_shares": None,
                    "preferred_percent": None,
                    "total_shares": "250",
                    "total_percent": "25.25",
                    "last_change_date": "2023-12-01",
                    "class_positions": [
                        {"share_class": "ON", "shares": "250", "percent": None}
                    ],
                }
            ],
        }
    finally:
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    text(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
                )
        finally:
            await engine.dispose()
