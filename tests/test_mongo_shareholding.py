"""Shareholder positions come from one published CVM filing and retain provenance."""

import os
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from pymongo import AsyncMongoClient

from smaug.analysis.domain.shareholding import ShareholdingSnapshot
from smaug.analysis.infrastructure.mongo_shareholding import MongoShareholdingReader
from smaug.shared.source_inputs import SYNC_RUN_PREFIX
from tests.test_mongo_capital import FakeCollection

PUBLISHED = datetime(2026, 4, 30, tzinfo=UTC)


def _filing(row: int, *, holder: str = "10", version: int = 2) -> dict[str, Any]:
    return {
        "source": "cvm",
        "module": "SHAREHOLDER_POSITION",
        "cvm_code": "9512",
        "fetched_at": PUBLISHED,
        "run_id": SYNC_RUN_PREFIX + "run-test",
        "artifact_id": f"fre-v{version}",
        "request": {"source_row": row, "shareholder_id": holder},
        "payload": {
            "archive_year": "2026",
            "reference_date": "2025-12-31T00:00:00",
            "version": str(version),
            "document_id": "FRE2026",
            "shareholder_id": holder,
            "filed_fields": {
                "Acionista": " Holding Exemplo ",
                "Acionista_Controlador": "s",
                "Tipo_Pessoa_Acionista": "PJ",
                "Quantidade_Total_Acoes_Circulacao": "7700",
                "Percentual_Total_Acoes_Circulacao": "17,4821",
                "Quantidade_Acao_Preferencial_Circulacao": "NaN",
                "Percentual_Acao_Preferencial_Circulacao": "invalido",
                "Data_Ultima_Alteracao": "invalida",
            },
            "share_class_positions": [
                {"Tipo_Classe_Acao_Preferencial": "A", "Quantidade_Acoes": "700"},
                {"Tipo_Classe_Acao_Preferencial": "", "Quantidade_Acoes": "250"},
                None,
            ],
        },
    }


@pytest.mark.skipif(
    not os.environ.get("SMAUG_TEST_MONGO_URI"),
    reason="Set SMAUG_TEST_MONGO_URI to verify published shareholder filings",
)
async def test_reader_selects_one_published_filing_and_requires_batch_validation() -> (
    None
):
    name = f"shareholders_test_{uuid4().hex}"
    async with AsyncMongoClient(os.environ["SMAUG_TEST_MONGO_URI"]) as client:
        database = client[name]
        reader = MongoShareholdingReader(
            database.raw,
            registrant_resolver=lambda _: "9512",
            validation_collection=database.validation,
            published_at=PUBLISHED,
        )
        newer = _filing(1, version=3)
        newer["fetched_at"] = datetime(2026, 5, 1, tzinfo=UTC)
        related = _filing(20, holder="20")
        fields = related["payload"]["filed_fields"]
        fields.update(Acionista="Custodiante", ID_Acionista_Relacionado="10")
        fields["Acionista_Controlador"] = "N"
        first = _filing(10)
        try:
            await database.raw.insert_many([newer, related, first, _filing(10)])

            snapshot = await reader.latest("PETR4")
            assert snapshot is not None
            assert (
                snapshot.document_id,
                snapshot.reference_date,
                snapshot.version,
            ) == ("FRE2026", date(2025, 12, 31), 2)
            assert snapshot.artifact_id == "fre-v2"
            assert [item.name for item in snapshot.positions] == [
                "Holding Exemplo",
                "Custodiante",
            ]
            (holder,) = snapshot.direct_positions
            assert holder.is_controller is True
            assert holder.total_percent == Decimal("17.4821")
            assert holder.preferred_shares is None
            assert holder.preferred_percent is None
            assert holder.last_change_date is None
            (share_class,) = holder.class_positions
            assert (share_class.share_class, share_class.shares) == ("A", Decimal(700))

            report = {
                "source": "cvm",
                "module": "SHAREHOLDER_POSITION",
                "artifact_id": "fre-v2",
            }
            await database.validation.insert_one(
                {**report, "status": "quarantined", "recorded_at": PUBLISHED}
            )
            assert await reader.latest("PETR4") is None
            await database.validation.insert_one(
                {**report, "status": "accepted", "recorded_at": newer["fetched_at"]}
            )
            assert await reader.latest("PETR4") == snapshot
        finally:
            await client.drop_database(name)


@pytest.mark.parametrize(
    "failure",
    ["empty", "malformed_request", "bad_filing", "no_row", "conflict", "bad_holder"],
)
async def test_reader_returns_no_snapshot_for_incomplete_or_conflicting_rows(
    failure: str,
) -> None:
    filing = _filing(1)
    documents = [filing]
    if failure == "empty":
        documents.clear()
    elif failure == "malformed_request":
        filing["request"] = None
    elif failure == "bad_filing":
        filing["payload"]["version"] = "broken"
    elif failure == "no_row":
        filing["request"] = {}
    elif failure == "conflict":
        conflicting = _filing(1)
        conflicting["payload"]["filed_fields"]["Acionista"] = "Conflito"
        documents.append(conflicting)
    elif failure == "bad_holder":
        filing["payload"]["filed_fields"].pop("Acionista")

    reader = MongoShareholdingReader(
        FakeCollection(documents), registrant_resolver=lambda _: "9512"
    )
    assert await reader.latest("PETR4") is None


async def test_reader_keeps_legacy_row_identity_without_batch_metadata() -> None:
    filing = _filing(1)
    filing["request"].pop("source_row")
    filing.pop("artifact_id")
    reader = MongoShareholdingReader(
        FakeCollection([filing]), registrant_resolver=lambda _: "9512"
    )

    snapshot = await reader.latest("PETR4")

    assert snapshot is not None
    assert snapshot.artifact_id is None
    assert snapshot.direct_positions[0].shareholder_id == "10"


def _copy(filing: dict[str, Any], artifact: str, row: int) -> dict[str, Any]:
    payload = {**filing["payload"], "source_row": row}
    return {
        **filing,
        "artifact_id": artifact,
        "request": {**filing["request"], "source_row": row},
        "payload": {**payload, "company_name": f"Name in {artifact}"},
    }


async def _read(documents: list[dict[str, Any]]) -> ShareholdingSnapshot | None:
    return await MongoShareholdingReader(
        FakeCollection(documents), registrant_resolver=lambda _: "9512"
    ).latest("PETR4")


@pytest.mark.parametrize("shift", [1, 155])
async def test_republished_rows_are_not_new_or_conflicting_shareholders(
    shift: int,
) -> None:
    second = _filing(2, holder="20")
    second["payload"]["filed_fields"]["Acionista"] = "Outro"
    original = [_copy(_filing(1), "first", 1), _copy(second, "first", 2)]
    republished = [
        _copy(_filing(1), "second", 1 + shift),
        _copy(second, "second", 2 + shift),
    ]

    before = await _read(original)
    after = await _read(original + republished)

    assert before is not None
    assert after is not None
    assert [position.shareholder_id for position in after.positions] == ["10", "20"]
    assert after.positions == before.positions
    # An archive may have stored only the rows that looked different.
    assert await _read(original + republished[1:]) == after


async def test_separate_links_of_one_shareholder_remain_separate() -> None:
    other = _filing(2)
    other["payload"]["filed_fields"]["Quantidade_Total_Acoes_Circulacao"] = "10"
    rows = [_copy(_filing(1), "first", 1), _copy(other, "first", 2)]
    snapshot = await _read([*rows, _copy(other, "second", 9)])
    assert snapshot is not None
    assert len(snapshot.positions) == 2


async def test_archives_with_different_positions_are_not_chosen_by_order() -> None:
    changed = _filing(1)
    changed["payload"]["filed_fields"]["Percentual_Total_Acoes_Circulacao"] = "20"
    documents = [_copy(_filing(1), "first", 1), _copy(changed, "second", 9)]
    assert await _read(documents) is None
