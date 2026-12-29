"""Exercise the CLI publication and the PostgreSQL-only read contracts."""

import os
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from alembic.config import Config
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from pymongo import AsyncMongoClient
from scripts.distribution_snapshot import MISSING_TICKER_SECTIONS_SQL
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from smaug.analysis.domain.entities import TickerAnalysis
from smaug.analysis.domain.indicators import (
    CALCULATION_CONTRACT_VERSION,
    Indicators,
)
from smaug.analysis.infrastructure.mongo_incremental import MongoRefreshInputs
from smaug.analysis.infrastructure.sql_incremental import SqlRefreshCheckpoint
from smaug.analysis.infrastructure.sql_price_refresh import SqlPriceRefreshRepository
from smaug.analysis.infrastructure.sql_repository import SqlAlchemyAnalysisRepository
from smaug.analysis.infrastructure.sql_ticker_sections import (
    dividend_histories,
    shareholder_positions,
)
from smaug.entrypoints import api, cli
from smaug.portfolio.domain.share_classes import (
    PerShareClass,
    ShareClassMapping,
    ShareKind,
)
from smaug.portfolio.domain.taxonomy import Classification
from smaug.shared.config import Settings
from smaug.shared.ui_revision import UiRevisionReader
from tests.test_mongo_dividends import _document
from tests.test_mongo_shareholding import _filing


def _migrate(connection: Connection) -> None:
    revisions = ScriptDirectory.from_config(Config("alembic.ini")).iterate_revisions(
        "head", "base"
    )
    with Operations.context(MigrationContext.configure(connection)):
        for revision in reversed(list(revisions)):
            revision.module.upgrade()


@pytest.mark.skipif(
    not (
        os.environ.get("SMAUG_TEST_POSTGRES_URI")
        and os.environ.get("SMAUG_TEST_MONGO_URI")
    ),
    reason="Set the test MongoDB and PostgreSQL URIs to exercise publication",
)
async def test_backfill_and_validation_only_refresh_publish_without_api_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    name = f"section_publication_{uuid4().hex}"
    settings = Settings(
        postgres_uri=os.environ["SMAUG_TEST_POSTGRES_URI"],
        mongo_uri=os.environ["SMAUG_TEST_MONGO_URI"],
        mongo_db=name,
        runtime_context="development",
    )
    engine = create_async_engine(
        settings.postgres_uri, connect_args={"server_settings": {"search_path": name}}
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    analyses = SqlAlchemyAnalysisRepository(sessions)
    dividends = dividend_histories(sessions)
    shareholders = shareholder_positions(sessions)
    revision = UiRevisionReader(sessions)
    checkpoints = SqlRefreshCheckpoint(sessions)
    status = SqlPriceRefreshRepository(sessions)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "create_engine", lambda _: engine)
    monkeypatch.setattr(cli, "_run_sync_cotahist", AsyncMock(return_value=0))
    monkeypatch.setattr(api, "_repository", analyses)
    monkeypatch.setattr(api, "_dividends", dividends)
    monkeypatch.setattr(api, "_shareholders", shareholders)
    monkeypatch.setattr(api, "_ui_revision", revision)

    async with AsyncMongoClient(settings.mongo_uri) as mongo:
        database = mongo[name]
        try:
            async with engine.begin() as connection:
                await connection.execute(text(f"CREATE SCHEMA {name}"))
                await connection.run_sync(_migrate)
            await analyses.save(
                TickerAnalysis(
                    ticker="PETR4",
                    classification=Classification(setor="Fixture"),
                    reference_date=date(2025, 12, 31),
                    computed_at=datetime(2026, 4, 30, tzinfo=UTC),
                    indicators=Indicators(),
                    cd_cvm="9512",
                    calculation_contract_version=CALCULATION_CONTRACT_VERSION,
                    share_class_mappings=(
                        ShareClassMapping(
                            "9512:PN",
                            "PETR4",
                            ShareKind.PREFERRED,
                            PerShareClass.PREFERRED,
                        ),
                    ),
                )
            )
            await database.raw_ingestions.insert_many(
                [
                    {**_document("PN"), "ticker": "PETR4"},
                    {**_filing(10), "run_id": "fixture"},
                ]
            )
            inputs = MongoRefreshInputs(database)
            await checkpoints.save(await inputs.checkpoint())
            initial_revision = await revision.latest()
            assert await dividends.get("PETR4") is None
            async with sessions() as session:
                assert await session.scalar(text(MISSING_TICKER_SECTIONS_SQL)) == 2
            assert await cli._run_publish_sections() == 2
            assert await cli._run_publish_sections() == 0
            async with sessions() as session:
                assert await session.scalar(text(MISSING_TICKER_SECTIONS_SQL)) == 0
            published_revision = await revision.latest()
            assert published_revision != initial_revision
            holding = await shareholders.get("PETR4")
            assert holding is not None
            assert holding.snapshot is not None
            assert holding.snapshot.artifact_id == "fre-v2"

            # A rejected B3 validation can arrive without inserting any cash event.
            report = {
                "report_id": "test-quarantined",
                "source": "b3",
                "module": "CASH_DIVIDEND_B3",
                "batch": "GetListedCashDividends:PETR",
                "recorded_at": datetime(2026, 5, 1, tzinfo=UTC),
                "status": "quarantined",
                "observations": {"coverage_established": False},
            }
            inserted = await database.ingestion_validations.insert_one(dict(report))
            assert await revision.latest() == published_revision
            assert await cli._refresh_mirrored_prices(engine, status) == 0
            updated = await dividends.get("PETR4")
            assert updated is not None
            assert updated.coverage == "unavailable"
            assert updated.source.validation == str(inserted.inserted_id)
            assert await shareholders.get("PETR4") == holding
            assert await checkpoints.read() == await inputs.checkpoint()
            assert await revision.latest() != published_revision

            await database.ingestion_validations.insert_one(
                {
                    **report,
                    "report_id": "test-accepted",
                    "recorded_at": datetime(2026, 5, 2, tzinfo=UTC),
                    "status": "accepted",
                    "observations": {"coverage_established": True},
                }
            )
            assert await cli._refresh_mirrored_prices(engine, status) == 0
            await database.raw_ingestions.insert_one(
                {**_filing(10, version=3), "run_id": "fixture"}
            )
            assert await cli._refresh_mirrored_prices(engine, status) == 0
            last_revision = await revision.latest()
            assert await cli._refresh_mirrored_prices(engine, status) == 0
            assert await revision.latest() == last_revision

            await database.raw_ingestions.delete_many({})
            await database.ingestion_validations.delete_many({})
            assert await cli._run_publish_sections() == 0
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api.app), base_url="http://test"
            ) as client:
                cash = await client.get("/dividends/PETR4/history")
                owners = await client.get("/shareholders/PETR4/position")
                token = await client.get("/data/revision")
            assert cash.status_code == owners.status_code == token.status_code == 200
            assert cash.json()["coverage"] == owners.json()["coverage"] == "available"
            assert cash.json()["events"][0]["amount_per_share"] == "0.000006"
            assert owners.json()["version"] == 3
            assert token.json()["revision"] == last_revision
        finally:
            try:
                await mongo.drop_database(name)
                async with engine.begin() as connection:
                    await connection.execute(
                        text(f"DROP SCHEMA IF EXISTS {name} CASCADE")
                    )
            finally:
                await engine.dispose()
