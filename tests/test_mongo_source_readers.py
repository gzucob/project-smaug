"""Frozen source parity, admitted revisions and source-independent analysis."""

import asyncio
import csv
import io
import json
import os
import socket
import zipfile
from collections.abc import Sequence
from dataclasses import asdict, is_dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from beanie import init_beanie
from bson import ObjectId
from pymongo import AsyncMongoClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from smaug.analysis.domain.entities import TickerAnalysis
from smaug.analysis.domain.incremental import RefreshScope
from smaug.analysis.domain.outcomes import AnalysisStatus, NoAnalysisReason
from smaug.analysis.domain.price_refresh import PriceRefreshStatus
from smaug.analysis.infrastructure.b3_prices import CotahistArchive, _reduce
from smaug.analysis.infrastructure.mongo_incremental import MongoRefreshInputs
from smaug.analysis.infrastructure.mongo_prices import MongoCotahistArchive
from smaug.analysis.infrastructure.quote_series import B3BaseChanges, B3PriceProvider
from smaug.analysis.infrastructure.sql_incremental import SqlRefreshCheckpoint
from smaug.analysis.infrastructure.sql_price_refresh import SqlPriceRefreshRepository
from smaug.analysis.infrastructure.sql_ticker_sections import shareholder_positions
from smaug.entrypoints import cli
from smaug.ingestion.application.source_inputs import MirrorSourceInputs
from smaug.ingestion.infrastructure.models import (
    SourceInputArchiveDocument,
    SourceInputRowDocument,
)
from smaug.ingestion.infrastructure.source_inputs import (
    LocalSourceInputReader,
    MongoSourceInputRepository,
)
from smaug.portfolio.infrastructure.cvm_registry import CvmCompanyRegistry
from smaug.portfolio.infrastructure.cvm_securities import CvmSecurityHistory
from smaug.portfolio.infrastructure.mongo_registry import (
    MongoCompanyRegistry,
    MongoSecurityHistory,
)
from smaug.shared.config import Settings
from smaug.shared.errors import SourceError, SourceMalformedError, SourceNotFoundError
from smaug.shared.source_inputs import MongoSourceInputs
from smaug.shared.ui_revision import UiRevisionReader
from tests.fakes import RecordingAnalysisRepository, SourceInputCollection
from tests.test_mongo_shareholding import _filing


class FrozenSources:
    def __init__(self) -> None:
        self.archives = SourceInputCollection()
        self.rows = SourceInputCollection()

    async def add(self, path: Path, *, observed_at: datetime | None = None) -> None:
        reader = LocalSourceInputReader(path)
        archive = await reader.inspect()
        rows = list(reader.rows())
        key = {
            "artifact_id": archive.artifact_id,
            "parser_version": archive.parser_version,
        }
        self.archives.documents.append(
            {
                **asdict(archive),
                "member_counts": dict(reader.member_counts()),
                "validation": "zip-crc-and-lossless-row-layout-v1",
                "price_basis": "as_traded" if archive.dataset == "COTAHIST" else None,
                "observed_at": observed_at or archive.observed_at,
            }
        )
        self.rows.documents.extend({**key, **asdict(row)} for row in rows)

    def reader(self) -> MongoSourceInputs:
        return MongoSourceInputs(self.archives, self.rows)


def frozen_files(tmp_path: Path) -> list[Path]:
    paths = []
    for year in range(2010, 2027):
        path = tmp_path / f"fca_cia_aberta_{year}.zip"
        members = {
            "geral": [
                {
                    "CNPJ_Companhia": "33.000.167/0001-01",
                    "Versao": "1",
                    "Codigo_CVM": "9512",
                    "Nome_Empresarial": "PETROLEO BRASILEIRO SA",
                    "Setor_Atividade": "Petroleo e Gas",
                    "Situacao_Registro_CVM": "ATIVO",
                },
                {
                    "CNPJ_Companhia": "33.000.167/0001-01",
                    "Versao": "2",
                    "Codigo_CVM": "9512",
                    "Nome_Empresarial": "PETROLEO BRASILEIRO SA PETROBRAS",
                    "Setor_Atividade": "Petroleo e Gas",
                    "Situacao_Registro_CVM": "ATIVO",
                },
            ],
            "valor_mobiliario": [
                {
                    "CNPJ_Companhia": "33.000.167/0001-01",
                    "Versao": "2",
                    "Codigo_Negociacao": code,
                    "Mercado": "Bolsa",
                    "Sigla_Entidade_Administradora": "B3",
                    "Data_Fim_Negociacao": "",
                    "Data_Inicio_Listagem": "2015-01-01",
                    "Valor_Mobiliario": kind,
                    "Composicao_BDR_Unit": "",
                }
                for code, kind in (
                    ("PETR3", "Ações Ordinárias"),
                    ("PETR4", "Ações Preferenciais"),
                )
            ],
        }
        with zipfile.ZipFile(path, "w") as archive:
            for member, rows in members.items():
                stream = io.StringIO()
                writer = csv.DictWriter(stream, fieldnames=list(rows[0]), delimiter=";")
                writer.writeheader()
                writer.writerows(rows)
                archive.writestr(
                    f"fca_cia_aberta_{member}_{year}.csv",
                    stream.getvalue().encode("latin-1"),
                )
        paths.append(path)
    lines = Path("tests/fixtures/cotahist_sample.txt").read_text().splitlines()
    lines[-1] = lines[-1][:31] + f"{len(lines):011d}" + lines[-1][42:]
    for year in range(1986, 2027):
        if year == 2015:
            continue
        empty = tmp_path / f"COTAHIST_A{year}.ZIP"
        header = lines[0].replace("2015", str(year))
        trailer = lines[-1].replace("2015", str(year))
        trailer = trailer[:31] + f"{2:011d}" + trailer[42:]
        with zipfile.ZipFile(empty, "w") as archive:
            archive.writestr(f"COTAHIST_A{year}.TXT", header + "\n" + trailer)
        paths.append(empty)
    path = tmp_path / "COTAHIST_A2015.ZIP"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("COTAHIST_A2015.TXT", "\n".join(lines))
    paths.append(path)
    return paths


def canonical(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return canonical(asdict(value))
    if isinstance(value, dict):
        return {str(key): canonical(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [canonical(item) for item in value]
    if isinstance(value, (date, datetime, Decimal)):
        return str(value)
    return value


def deny_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    from smaug.portfolio.domain.taxonomy import TAXONOMY_SNAPSHOT

    permitted = {TAXONOMY_SNAPSHOT.resolve()}
    original_open = Path.open

    def guarded_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path.resolve() in permitted:
            return original_open(path, *args, **kwargs)
        raise AssertionError(f"financial source file I/O: {path}")

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("financial source I/O reached a database-only reader")

    monkeypatch.setattr(Path, "open", guarded_open)
    monkeypatch.setattr(zipfile, "ZipFile", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "request", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


async def test_frozen_prices_identity_history_and_provenance_without_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = frozen_files(tmp_path)
    source = FrozenSources()
    for path in files:
        await source.add(path)
    async with httpx.AsyncClient() as http:
        reference_registry = CvmCompanyRegistry(
            http, year=2026, cache_dir=str(tmp_path)
        )
        reference_identities = await reference_registry.resolve_all(("PETR3", "PETR4"))
        reference_history = CvmSecurityHistory(
            http, through=2026, cache_dir=str(tmp_path)
        )
        reference_names = await reference_history.names()
        reference_classes = await reference_history.period_share_classes()
        reference_archive = CotahistArchive(
            http, cache_dir=str(tmp_path), today=lambda: date(2016, 1, 1)
        )
        reference_prices = await B3PriceProvider(
            reference_archive, today=lambda: date(2015, 1, 6)
        ).year_prices("PETR4", 2015)
        reference_changes = await B3BaseChanges(reference_archive).base_changes(
            "CEGR3", [2015]
        )
        reference_quotes = _reduce(files[-1])
    inputs = source.reader()
    revisions = await inputs.pin()
    expected_provenance = {
        "year": 2026,
        "source": "cvm_fca",
        "source_url": revisions[("FCA", 2026)].source_url,
        "artifact_id": revisions[("FCA", 2026)].artifact_id,
    }
    # Mongo readers consume fields extracted by ingestion, never the original
    # fixed-width line retained for audit/replay.
    for doc in source.rows.documents:
        doc["fields"].pop("record", None)
    deny_sources(monkeypatch)
    registry = MongoCompanyRegistry(inputs, year=2026)
    assert await registry.resolve_all(("PETR3", "PETR4")) == reference_identities
    assert canonical(await registry.provenance()) == expected_provenance
    history = MongoSecurityHistory(inputs, through=2026)
    assert (await history.names())("PETR4") == reference_names("PETR4")
    assert (await history.period_share_classes())(
        "33.000.167/0001-01", 2015
    ) == reference_classes("33.000.167/0001-01", 2015)
    archive = MongoCotahistArchive(inputs)
    assert await archive.year(2015) == reference_quotes
    assert await B3PriceProvider(archive).year_prices("PETR4", 2015) == reference_prices
    assert (
        await B3BaseChanges(archive).base_changes("CEGR3", [2015]) == reference_changes
    )
    tickers, identities = await cli._universe_tickers(
        Settings(cvm_fca_year=2026), inputs, SourceInputCollection()
    )
    assert tickers == ("PETR3", "PETR4")
    assert identities == reference_identities


async def test_incomplete_or_unsupported_sources_are_not_admitted(
    tmp_path: Path,
) -> None:
    source = FrozenSources()
    await source.add(frozen_files(tmp_path)[-1])
    source.archives.documents[0]["parser_version"] = "future-parser"
    with pytest.raises(
        SourceNotFoundError, match="missing_mirrored_source:COTAHIST:2015"
    ):
        await MongoCotahistArchive(source.reader()).year(2015)
    source.archives.documents.clear()
    with pytest.raises(SourceNotFoundError):
        await MongoCotahistArchive(source.reader()).year(2015)


async def test_missing_rows_never_publish_a_partial_series(tmp_path: Path) -> None:
    source = FrozenSources()
    await source.add(frozen_files(tmp_path)[-1])
    source.rows.documents.pop(2)
    archive = MongoCotahistArchive(source.reader())
    with pytest.raises(SourceMalformedError, match="incomplete_mirrored_member"):
        await archive.year(2015)
    assert archive._years == {}


async def test_prefetch_retries_a_missing_mirror_row_on_the_next_read(
    tmp_path: Path,
) -> None:
    source = FrozenSources()
    tape = frozen_files(tmp_path)[-1]
    await source.add(tape)
    missing = source.rows.documents.pop(2)
    archive = MongoCotahistArchive(source.reader())

    with pytest.raises(ValueError, match="between 1 and 3"):
        await archive.preload(concurrency=4)
    await archive.preload(concurrency=1)
    with pytest.raises(SourceMalformedError, match="incomplete_mirrored_member"):
        await archive.year(2015)

    source.rows.documents.append(missing)
    expected = _reduce(tape)
    await archive.preload(concurrency=1)
    source.rows.documents.clear()
    assert await archive.year(2015) == expected


async def test_the_price_mirror_requires_one_identified_tape_member(
    tmp_path: Path,
) -> None:
    source = FrozenSources()
    await source.add(frozen_files(tmp_path)[-1])
    source.archives.documents[0]["member_counts"]["second-member.TXT"] = 1
    archive = MongoCotahistArchive(source.reader())

    with pytest.raises(SourceMalformedError, match="ambiguous_mirrored_cotahist:2015"):
        await archive.year(2015)


async def test_price_mirror_merges_cursor_batches_and_rejects_a_malformed_spot_row(
    tmp_path: Path,
) -> None:
    lines = Path("tests/fixtures/cotahist_sample.txt").read_text("latin-1").splitlines()
    rows = lines[1:-1] * 500
    trailer = lines[-1][:31] + f"{len(rows) + 2:011d}" + lines[-1][42:]
    tape = tmp_path / "COTAHIST_A2015.ZIP"
    with zipfile.ZipFile(tape, "w") as archive:
        archive.writestr("COTAHIST_A2015.TXT", "\n".join([lines[0], *rows, trailer]))
    source = FrozenSources()
    await source.add(tape)

    expected = _reduce(tape)
    assert expected
    assert await MongoCotahistArchive(source.reader()).year(2015) == expected

    spot = next(
        document["fields"]
        for document in source.rows.documents
        if document["fields"]["TIPREG"] == "01"
        and document["fields"]["TPMERC"] == "010"
    )
    spot["PREULT"] = "broken"
    with pytest.raises(SourceMalformedError, match="malformed_mirrored_cotahist:2015"):
        await MongoCotahistArchive(source.reader()).year(2015)


async def test_republication_is_pinned_for_the_whole_run(tmp_path: Path) -> None:
    source = FrozenSources()
    files = frozen_files(tmp_path)
    await source.add(files[-1], observed_at=datetime(2026, 1, 1, tzinfo=UTC))
    inputs = source.reader()
    before = await inputs.revision("COTAHIST", 2015)
    source.archives.documents.append(
        {
            **source.archives.documents[0],
            "artifact_id": "sha256:replacement",
            "observed_at": datetime(2026, 2, 1, tzinfo=UTC),
        }
    )
    assert await inputs.revision("COTAHIST", 2015) == before
    assert (
        await source.reader().revision("COTAHIST", 2015)
    ).artifact_id == "sha256:replacement"


@pytest.mark.skipif(
    not os.environ.get("SMAUG_TEST_MONGO_URI"),
    reason="Set SMAUG_TEST_MONGO_URI for isolated Mongo source parity",
)
async def test_real_mongo_admission_and_offline_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = frozen_files(tmp_path)
    expected = _reduce(files[-1])
    client = AsyncMongoClient(os.environ["SMAUG_TEST_MONGO_URI"])
    db = client[f"smaug_phase2_test_{uuid4().hex}"]
    try:
        await init_beanie(
            database=db,
            document_models=[SourceInputArchiveDocument, SourceInputRowDocument],
        )
        for path in files:
            await MirrorSourceInputs(MongoSourceInputRepository()).execute(
                LocalSourceInputReader(path)
            )
        inputs = MongoSourceInputs(db["source_input_archives"], db["source_input_rows"])
        await inputs.pin()
        deny_sources(monkeypatch)
        assert await MongoCotahistArchive(inputs).year(2015) == expected
        assert (
            await MongoCompanyRegistry(inputs, year=2026).resolve("PETR4")
        ).cd_cvm == "9512"
    finally:
        await client.drop_database(db.name)
        await client.close()


def frozen_raw() -> list[dict[str, Any]]:
    docs = []
    accounts = {
        "BPA": [
            ("1", "Ativo Total", "1000"),
            ("1.01", "Ativo Circulante", "400"),
            ("1.01.01", "Caixa e Equivalentes de Caixa", "100"),
        ],
        "BPP": [
            ("2.01", "Passivo Circulante", "200"),
            ("2.01.04", "Empréstimos e Financiamentos", "50"),
            ("2.02.01", "Empréstimos e Financiamentos", "150"),
            ("2.03", "Patrimônio Líquido Consolidado", "600"),
        ],
        "DRE": [
            ("3.01", "Receita de Venda de Bens e/ou Serviços", "900"),
            ("3.03", "Resultado Bruto", "300"),
            ("3.05", "Resultado Antes do Resultado Financeiro", "200"),
            ("3.11", "Lucro/Prejuízo Consolidado do Período", "120"),
        ],
        "DFC": [
            ("6.01", "Caixa Líquido Atividades Operacionais", "500"),
            ("6.01.01.04", "Depreciação e amortização", "80"),
            ("6.02.01", "Aquisição de Imobilizado", "-150"),
        ],
    }
    for reference in ("2015-03-31", "2015-06-30", "2015-09-30", "2015-12-31"):
        for module, values in accounts.items():
            docs.append(
                {
                    "ticker": "PETR4",
                    "source": "cvm",
                    "cvm_code": "9512",
                    "module": module,
                    "fetched_at": datetime(2016, 1, 1, tzinfo=UTC),
                    "payload": {
                        "reference_date": reference,
                        "document_type": "DFP"
                        if reference.endswith("12-31")
                        else "ITR",
                        "balance_type": "con",
                        "version": 1,
                        "period_start_date": "2015-01-01",
                        "accounts": [
                            {"code": code, "name": name, "quantity": quantity}
                            for code, name, quantity in values
                        ],
                    },
                }
            )
    docs.append(
        {
            "ticker": "PETR4",
            "source": "cvm",
            "cvm_code": "9512",
            "module": "CAPITAL",
            "fetched_at": datetime(2016, 1, 1, tzinfo=UTC),
            "payload": {
                "reference_date": "2015-12-31",
                "version": 1,
                "common_shares": 100,
                "preferred_shares": 100,
                "total_shares": 200,
                "approval_date": "2015-01-01",
            },
        }
    )
    return docs


def compose_analysis(
    module: Any,
    source: FrozenSources,
    raw: SourceInputCollection,
    monkeypatch: pytest.MonkeyPatch,
    *,
    settings: Settings,
    store: Any,
    engine: Any | None = None,
    database: Any | None = None,
    disclosure_status: SourceInputCollection | None = None,
) -> AsyncMock:
    """Wire the analysis to frozen inputs and return the section publisher."""
    publish = AsyncMock(return_value=0)

    class Client:
        def __getitem__(self, name: str) -> Any:
            if database is not None:
                return database
            return {
                "source_input_archives": source.archives,
                "source_input_rows": source.rows,
                "raw_ingestions": raw,
                "ingestion_validations": SourceInputCollection(),
                "financial_disclosure_status": disclosure_status
                or SourceInputCollection(),
            }

        async def close(self) -> None:
            pass

    class Engine:
        async def dispose(self) -> None:
            pass

    async def init(_: Any) -> Client:
        return Client()

    succession = module.CodeSuccession
    monkeypatch.setattr(
        module,
        "CodeSuccession",
        lambda *args, **kwargs: succession(
            *args, today=lambda: date(2015, 1, 6), **kwargs
        ),
    )
    analyze = module.AnalyzePortfolioUseCase
    monkeypatch.setattr(
        module,
        "AnalyzePortfolioUseCase",
        lambda *args, **kwargs: analyze(
            *args,
            clock=lambda: datetime(2016, 1, 7, tzinfo=UTC),
            id_factory=lambda: "frozen-reference",
            **kwargs,
        ),
    )
    monkeypatch.setattr(
        module,
        "B3PriceProvider",
        lambda archive: B3PriceProvider(archive, today=lambda: date(2015, 1, 6)),
    )
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(module, "init_database", init)
    monkeypatch.setattr(module, "create_engine", lambda _: engine or Engine())
    if engine is None:
        monkeypatch.setattr(module, "create_session_factory", lambda _: None)
        monkeypatch.setattr(module, "_publish_sections", publish)
    else:
        monkeypatch.setattr(
            module, "create_session_factory", lambda _: async_sessionmaker(engine)
        )
    monkeypatch.setattr(module, "SqlAlchemyAnalysisRepository", lambda _: store)
    return publish


async def run_composed_analysis(
    module: Any,
    source: FrozenSources,
    raw: SourceInputCollection,
    monkeypatch: pytest.MonkeyPatch,
    *,
    settings: Settings,
    repository: Any | None = None,
    engine: Any | None = None,
    database: Any | None = None,
) -> Any:
    store = repository or RecordingAnalysisRepository()
    publish = compose_analysis(
        module,
        source,
        raw,
        monkeypatch,
        settings=settings,
        store=store,
        engine=engine,
        database=database,
    )
    result = await module._run_analyze((), whole_exchange=True)
    assert result == 0
    if engine is None:
        publish.assert_awaited_once()
        assert set(publish.await_args.args[2]) == {a.ticker for a in store.saved}
    return store


def analysis_contract(store: Any) -> dict[str, Any]:
    analyses = [canonical(item) for item in store.saved]
    outcomes = [canonical(item) for item in store.outcomes]
    for item in analyses + outcomes:
        for key in ("computed_at", "recorded_at", "run_id"):
            item.pop(key, None)
    return {"analyses": analyses, "outcomes": outcomes}


async def test_full_composed_analysis_matches_frozen_reference_without_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = json.loads(
        Path("tests/fixtures/mongo_analysis_reference.json").read_text()
    )
    files = frozen_files(tmp_path)
    source = FrozenSources()
    for path in files:
        await source.add(path)
    raw = SourceInputCollection(frozen_raw())
    deny_sources(monkeypatch)
    store = await run_composed_analysis(
        cli, source, raw, monkeypatch, settings=Settings(cvm_fca_year=2026)
    )
    assert len(store.saved) == 4
    assert analysis_contract(store) == expected


def count_identity_resolutions(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []
    resolve_all = MongoCompanyRegistry.resolve_all

    async def counted(self: MongoCompanyRegistry, tickers: Any) -> Any:
        calls.append(tuple(tickers))
        return await resolve_all(self, tickers)

    monkeypatch.setattr(MongoCompanyRegistry, "resolve_all", counted)
    return calls


@pytest.mark.parametrize(
    ("tickers", "whole_exchange", "deferred", "resolved", "saved", "skipped"),
    [
        (("PETR4",), False, False, ("PETR4",), {"PETR4"}, {}),
        (
            ("PETR4", "XXXX3"),
            False,
            False,
            ("PETR4", "XXXX3"),
            {"PETR4"},
            {"XXXX3": NoAnalysisReason.UNRESOLVED_SECURITY_IDENTITY},
        ),
        (
            ("PETR4",),
            False,
            True,
            ("PETR4",),
            set(),
            {"PETR4": NoAnalysisReason.SOURCE_INGESTION_DEFERRED},
        ),
        ((), True, False, ("PETR3", "PETR4"), {"PETR3", "PETR4"}, {}),
        (
            (),
            True,
            True,
            ("PETR3", "PETR4"),
            set(),
            {
                "PETR3": NoAnalysisReason.SOURCE_INGESTION_DEFERRED,
                "PETR4": NoAnalysisReason.SOURCE_INGESTION_DEFERRED,
            },
        ),
    ],
    ids=[
        "explicit",
        "explicit-unresolved",
        "explicit-deferred",
        "whole-exchange",
        "whole-exchange-deferred",
    ],
)
async def test_analysis_resolves_the_selected_identities_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tickers: tuple[str, ...],
    whole_exchange: bool,
    deferred: bool,
    resolved: tuple[str, ...],
    saved: set[str],
    skipped: dict[str, NoAnalysisReason],
) -> None:
    source = FrozenSources()
    for path in frozen_files(tmp_path):
        await source.add(path)
    store = RecordingAnalysisRepository()
    compose_analysis(
        cli,
        source,
        SourceInputCollection(frozen_raw()),
        monkeypatch,
        settings=Settings(cvm_fca_year=2026),
        store=store,
        disclosure_status=SourceInputCollection(
            [
                {
                    "state": "issuer_error",
                    "code": "9512",
                    "archive": "DFP 2015",
                    "detail": "rejected filing",
                }
            ]
            if deferred
            else []
        ),
    )
    calls = count_identity_resolutions(monkeypatch)

    result = await cli._run_analyze(tickers, whole_exchange=whole_exchange)

    assert result == int(bool(skipped))
    assert calls == [resolved]
    assert {analysis.ticker for analysis in store.saved} == saved
    assert {
        outcome.ticker: outcome.no_analysis_reason
        for outcome in store.outcomes
        if outcome.status is AnalysisStatus.SKIPPED
    } == skipped
    assert "artifact=sha256:" in capsys.readouterr().out


async def test_price_refresh_resolves_identities_once_and_defers_blocked_tickers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = FrozenSources()
    for path in frozen_files(tmp_path):
        await source.add(path)
    store = RecordingAnalysisRepository()
    store.saved = [
        SimpleNamespace(ticker=ticker, cd_cvm=code, view="ttm_live")
        for ticker, code in (("PETR4", "9512"), ("PETR3", "9512"), ("XXXX3", "1"))
    ]
    compose_analysis(
        cli,
        source,
        SourceInputCollection(frozen_raw()),
        monkeypatch,
        settings=Settings(cvm_fca_year=2026),
        store=store,
    )
    refresh = AsyncMock()
    monkeypatch.setattr(
        cli, "RefreshPricesUseCase", lambda *_, **__: SimpleNamespace(execute=refresh)
    )
    calls = count_identity_resolutions(monkeypatch)

    result = await cli._run_analyze(
        (),
        refresh_prices=True,
        refresh_scope=RefreshScope(
            issuers=frozenset({"1"}),
            compare_prices=False,
            ingestion_errors={"9512": "DFP 2015: rejected filing"},
        ),
    )

    assert result == 0
    assert calls == [("PETR3", "PETR4", "XXXX3")]
    refresh.assert_awaited_once()
    assert refresh.await_args is not None
    assert refresh.await_args.args == (("PETR3", "PETR4", "XXXX3"),)
    options = refresh.await_args.kwargs
    assert options["issuers"] == {"PETR3": "9512", "PETR4": "9512", "XXXX3": "1"}
    assert options["forced"] == {"XXXX3"}
    assert {
        ticker: (issue.reason, issue.no_analysis_reason)
        for ticker, issue in options["deferred"].items()
    } == {
        "PETR3": ("ingestion_deferred", NoAnalysisReason.SOURCE_INGESTION_DEFERRED),
        "PETR4": ("ingestion_deferred", NoAnalysisReason.SOURCE_INGESTION_DEFERRED),
        "XXXX3": ("identity_unresolved", NoAnalysisReason.UNRESOLVED_SECURITY_IDENTITY),
    }


@pytest.mark.skipif(
    not os.environ.get("SMAUG_TEST_MONGO_URI")
    or not os.environ.get("SMAUG_TEST_POSTGRES_URI"),
    reason="Set both database test URIs for isolated end-to-end persistence",
)
async def test_composed_offline_analysis_persists_and_reads_real_databases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from smaug.analysis.infrastructure.sql_repository import (
        SqlAlchemyAnalysisRepository,
    )
    from smaug.analysis.infrastructure.sqlalchemy_models import Base

    files = frozen_files(tmp_path)
    client = AsyncMongoClient(os.environ["SMAUG_TEST_MONGO_URI"])
    db = client[f"smaug_phase2_e2e_{uuid4().hex}"]
    schema = "phase2_e2e_" + uuid4().hex
    admin = create_async_engine(os.environ["SMAUG_TEST_POSTGRES_URI"])
    engine = create_async_engine(
        os.environ["SMAUG_TEST_POSTGRES_URI"],
        connect_args={"server_settings": {"search_path": schema}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    persisted = SqlAlchemyAnalysisRepository(sessions)

    class RecordingDatabase(RecordingAnalysisRepository):
        async def section_analyses(
            self, tickers: Sequence[str] | None
        ) -> list[TickerAnalysis]:
            return await persisted.section_analyses(tickers)

        async def save(self, analysis: Any) -> None:
            await persisted.save(analysis)
            await super().save(analysis)

        async def save_many(self, analyses: Sequence[TickerAnalysis]) -> None:
            await persisted.save_many(analyses)
            self.saved.extend(analyses)

        async def save_outcome(self, outcome: Any) -> None:
            await persisted.save_outcome(outcome)
            await super().save_outcome(outcome)

    try:
        async with admin.begin() as conn:
            await conn.execute(text("CREATE SCHEMA " + schema))
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await init_beanie(
            database=db,
            document_models=[SourceInputArchiveDocument, SourceInputRowDocument],
        )
        for path in files:
            await MirrorSourceInputs(MongoSourceInputRepository()).execute(
                LocalSourceInputReader(path)
            )
        await db["raw_ingestions"].insert_many(frozen_raw())
        expected = json.loads(
            Path("tests/fixtures/mongo_analysis_reference.json").read_text()
        )
        for path in files:
            path.unlink()
        deny_sources(monkeypatch)
        store = await run_composed_analysis(
            cli,
            FrozenSources(),
            SourceInputCollection(),
            monkeypatch,
            settings=Settings(cvm_fca_year=2026),
            repository=RecordingDatabase(),
            engine=engine,
            database=db,
        )
        assert analysis_contract(store) == expected
        for analysis in store.saved:
            rows = (
                await persisted.history(analysis.ticker)
                if analysis.view == "closed_year"
                else [await persisted.latest(analysis.ticker)]
            )
            assert analysis in rows

        # An older release stored another contract and repeated shareholders.
        filing = {
            **_filing(10),
            "run_id": "fixture",
            "fetched_at": datetime(2016, 1, 1, tzinfo=UTC),
        }
        await db["raw_ingestions"].insert_many(
            [filing, {**filing, "_id": ObjectId(), "request": {"source_row": 11}}]
        )
        monkeypatch.setattr(
            cli, "SqlAlchemyAnalysisRepository", SqlAlchemyAnalysisRepository
        )
        monkeypatch.setattr(cli, "_run_sync_cotahist", AsyncMock(return_value=0))
        assert await cli._run_publish_sections() > 0
        shareholders = shareholder_positions(sessions)
        expected_holders = await shareholders.get("PETR4")
        assert expected_holders is not None
        assert expected_holders.snapshot is not None
        assert len(expected_holders.snapshot.positions) == 1
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO ui_data_revision (id, generation) VALUES (1, 1)")
            )
            await conn.execute(
                text("UPDATE ticker_analysis SET calculation_contract_version = 'old'")
            )
            # This ticker keeps closed years only.
            await conn.execute(
                text(
                    "DELETE FROM ticker_analysis "
                    "WHERE ticker = 'PETR3' AND view = 'ttm_live'"
                )
            )
            await conn.execute(
                text("""
                    UPDATE ticker_sections SET payload = jsonb_set(
                        payload, '{snapshot,positions}',
                        payload #> '{snapshot,positions}'
                            || (payload #> '{snapshot,positions}'))
                    WHERE section = 'shareholders' AND ticker = 'PETR4'
                """)
            )
        repeated = await shareholders.get("PETR4")
        assert repeated is not None
        assert repeated.snapshot is not None
        assert len(repeated.snapshot.positions) == 2
        await SqlRefreshCheckpoint(sessions).save(
            await MongoRefreshInputs(db).checkpoint()
        )
        status = SqlPriceRefreshRepository(sessions)
        outdated = frozenset({"PETR3", "PETR4"})
        assert await persisted.outdated_tickers() == outdated

        # An interruption publishes nothing.
        with monkeypatch.context() as interrupted:
            interrupted.setattr(
                cli, "_publish_sections", AsyncMock(side_effect=OSError("stopped"))
            )
            with pytest.raises(OSError, match="stopped"):
                await cli._refresh_mirrored_prices(engine, status)
        assert await persisted.outdated_tickers() == outdated
        assert await shareholders.get("PETR4") == repeated

        # A failed ticker keeps its previous result and stays pending.
        with monkeypatch.context() as failed:
            failed.setattr(
                cli.BuildPriceHistoryUseCase,
                "execute",
                AsyncMock(side_effect=SourceError("unreadable")),
            )
            assert await cli._refresh_mirrored_prices(engine, status) == 0
        assert await persisted.outdated_tickers() == outdated
        assert {i.ticker for i in (await status.read()).issues} == outdated

        await status.save(PriceRefreshStatus())
        assert await cli._refresh_mirrored_prices(engine, status) == 0
        assert (await status.read()).issues == ()
        assert (await status.read()).updated_count == 2
        assert await persisted.outdated_tickers() == frozenset()
        assert await shareholders.get("PETR4") == expected_holders

        revision = await UiRevisionReader(sessions).latest()
        assert await cli._refresh_mirrored_prices(engine, status) == 0
        assert (await status.read()).updated_count == 0
        assert await UiRevisionReader(sessions).latest() == revision
    finally:
        await client.drop_database(db.name)
        await client.close()
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text("DROP SCHEMA IF EXISTS " + schema + " CASCADE"))
        await admin.dispose()


async def test_preload_bounds_reads_and_keeps_consumer_failures_visible() -> None:
    sources = FrozenSources()
    for year in range(2010, 2016):
        sources.archives.documents.append(
            {
                "dataset": "COTAHIST",
                "year": year,
                "parser_version": "source-inputs-v1",
                "validation": "zip-crc-and-lossless-row-layout-v1",
                "price_basis": "as_traded",
                "artifact_id": str(year),
                "source_url": "https://example.test",
                "observed_at": datetime(2026, 1, 1),
                "member_counts": {},
            }
        )

    class Archive(MongoCotahistArchive):
        active = 0
        peak = 0

        async def year(self, year: int) -> Any:
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                await asyncio.sleep(0.01)
                if year == 2012:
                    raise SourceMalformedError("malformed_mirrored_member:2012")
                return {}
            finally:
                self.active -= 1

    archive = Archive(sources.reader())
    await archive.preload(concurrency=2)
    assert archive.peak == 2
    with pytest.raises(SourceMalformedError, match="2012"):
        await archive.year(2012)


async def test_missing_historical_year_does_not_resolve_from_partial_names(
    tmp_path: Path,
) -> None:
    source = FrozenSources()
    for path in frozen_files(tmp_path):
        await source.add(path)
    source.archives.documents[:] = [
        doc
        for doc in source.archives.documents
        if (doc["dataset"], doc["year"]) != ("FCA", 2014)
    ]
    with pytest.raises(
        SourceNotFoundError, match="missing_mirrored_security_history:FCA:2014"
    ):
        await MongoSecurityHistory(source.reader(), through=2026).names()


@pytest.mark.parametrize(
    "damage", ["gap", "ignored_fields", "missing_type", "fractional", "missing_market"]
)
async def test_projected_prices_validate_ignored_rows_and_every_ordinal(
    tmp_path: Path, damage: str
) -> None:
    uri = os.environ.get("SMAUG_TEST_MONGO_URI")
    if not uri:
        pytest.skip("Set SMAUG_TEST_MONGO_URI for server-side source validation")
    client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(uri)
    database = client[f"smaug_projection_test_{uuid4().hex}"]
    try:
        await init_beanie(
            database=database,
            document_models=[SourceInputArchiveDocument, SourceInputRowDocument],
        )
        path = next(p for p in frozen_files(tmp_path) if p.name == "COTAHIST_A2015.ZIP")
        await MirrorSourceInputs(MongoSourceInputRepository()).execute(
            LocalSourceInputReader(path)
        )
        inputs = MongoSourceInputs(
            database["source_input_archives"], database["source_input_rows"]
        )
        archive = MongoCotahistArchive(inputs)
        assert await archive.year(2015) == _reduce(path)
        rows = database["source_input_rows"]
        if damage == "gap":
            await rows.delete_one({"ordinal": 2})
        elif damage == "ignored_fields":
            await rows.update_one({"ordinal": 1}, {"$set": {"fields": None}})
        elif damage == "missing_type":
            await rows.update_one({"ordinal": 1}, {"$unset": {"fields.TIPREG": ""}})
        elif damage == "fractional":
            await rows.update_one({"ordinal": 2}, {"$set": {"ordinal": 2.5}})
        else:
            await rows.update_one({"ordinal": 2}, {"$unset": {"fields.TPMERC": ""}})
        with pytest.raises(SourceMalformedError, match="mirrored_member"):
            await MongoCotahistArchive(inputs).year(2015)
    finally:
        await client.drop_database(database.name)
        await client.close()


async def test_mirrored_listing_matches_acquisition() -> None:
    from smaug.entrypoints.cli import _B3RegistrantAdapter
    from smaug.ingestion.infrastructure.b3_listed_company import (
        B3ListedCompany,
        B3ListedCompanyResolver,
    )
    from smaug.portfolio.infrastructure.mongo_listing import MongoRegistrantResolver

    payload = {
        "observed_at": "2026-10-01T00:00:00+00:00",
        "detail": {
            "codeCVM": "09512",
            "cnpj": "33.000.167/0001-01",
            "code": "PETR3",
            "isin": "BRPETRACNOR9",
            "dateQuotation": "01/01/2000",
            "market": "BOLSA",
            "otherCodes": [
                {"code": "PETR4", "isinCode": "BRPETRACNPR6"},
                {"code": "PETR"},
            ],
        },
        "supplement": {
            "codeCVM": "9512",
            "issuingCompany": "PETR",
            "tradingName": "PETROBRAS",
            "code": "PETR4",
            "quotedPerSharSince": "02/01/2000",
        },
    }
    company = B3ListedCompany(
        requested_root="PETR",
        issuing_company="PETR",
        trading_name="PETROBRAS",
        cvm_code="9512",
        supplement=payload["supplement"],
        detail=payload["detail"],
        quotation_date=date(2000, 1, 1),
    )

    class Resolver:
        async def resolve_by_cvm(self, *args: Any, **kwargs: Any) -> Any:
            return company

        def official_codes(self, value: Any) -> Any:
            return B3ListedCompanyResolver.official_codes(self, value)

    reference = await _B3RegistrantAdapter(Resolver()).resolve_by_cvm(
        "9512", cnpj="33.000.167/0001-01"
    )
    docs = SourceInputCollection(
        [
            {
                "source": "b3",
                "module": "LISTING_B3",
                "cvm_code": "9512",
                "payload": payload,
            }
        ]
    )
    actual = await MongoRegistrantResolver(docs).resolve_by_cvm(
        "9512", cnpj="33.000.167/0001-01"
    )
    assert actual == reference
    with pytest.raises(SourceMalformedError, match="mirrored_listing_cnpj_mismatch"):
        await MongoRegistrantResolver(docs).resolve_by_cvm(
            "9512", cnpj="00.000.000/0001-00"
        )
    with pytest.raises(SourceNotFoundError, match="missing_mirrored_listing"):
        await MongoRegistrantResolver(SourceInputCollection()).resolve_by_cvm("9512")


@pytest.mark.skipif(
    not os.environ.get("SMAUG_TEST_MONGO_URI"),
    reason="Set SMAUG_TEST_MONGO_URI for explicit preparation ingestion",
)
async def test_prepare_explicitly_mirrors_public_sources_before_analysis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import runpy

    fixture = runpy.run_path("scripts/installer/source_fixture.py")
    client = AsyncMongoClient(os.environ["SMAUG_TEST_MONGO_URI"])
    db = client[f"smaug_phase2_prepare_{uuid4().hex}"]

    class Client:
        def __getitem__(self, _: str) -> Any:
            return db

        async def close(self) -> None:
            pass

    async def init(_: Any) -> Any:
        await init_beanie(
            database=db,
            document_models=[SourceInputArchiveDocument, SourceInputRowDocument],
        )
        return Client()

    original_http = httpx.AsyncClient
    monkeypatch.setattr(cli, "init_database", init)
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: Settings(
            cvm_fca_year=2026, source_artifact_dir=str(tmp_path / "artifacts")
        ),
    )
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original_http(
            transport=httpx.MockTransport(fixture["source"]), **kwargs
        ),
    )
    try:
        assert await cli._run_prepare_source_inputs() == 0
        count = await db["source_input_rows"].count_documents({})
        assert count > 0
        assert await cli._run_prepare_source_inputs() == 0
        assert await db["source_input_rows"].count_documents({}) == count
        inputs = MongoSourceInputs(db["source_input_archives"], db["source_input_rows"])
        monkeypatch.setattr(httpx, "AsyncClient", original_http)
        deny_sources(monkeypatch)
        assert (
            await MongoCompanyRegistry(inputs, year=2026).resolve("PETR4")
        ).cd_cvm == "9512"
        assert (await MongoCotahistArchive(inputs).year(2026))[
            "PETR4"
        ].last_close == Decimal("10")
    finally:
        await client.drop_database(db.name)
        await client.close()


@pytest.mark.skipif(
    os.name == "nt" or not os.environ.get("SMAUG_TEST_MONGO_URI"),
    reason="Set SMAUG_TEST_MONGO_URI in a Linux test environment",
)
async def test_installed_price_sync_admits_b3_revision_and_cleans_source_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import runpy

    fixture = runpy.run_path("scripts/installer/source_fixture.py")
    year = date.today().year
    member = f"COTAHIST_A{year}.TXT"
    initial = fixture["cotahist"](year)
    with zipfile.ZipFile(io.BytesIO(initial)) as archive:
        records = archive.read(member).splitlines()
    extra = records[-2][:2] + f"{year}0701".encode() + records[-2][10:]
    records.insert(-1, extra)
    records[-1] = records[-1][:31] + f"{len(records):011d}".encode() + records[-1][42:]
    published = fixture["archive"]({member: b"\n".join(records) + b"\n"})
    requests: list[str] = []

    def source(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, content=published)

    settings = Settings(
        mongo_uri=os.environ["SMAUG_TEST_MONGO_URI"],
        mongo_db=f"smaug_price_sync_{uuid4().hex}",
        runtime_context="installation",
        source_artifact_dir=str(tmp_path / "installation"),
    )
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    original_http = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original_http(transport=httpx.MockTransport(source), **kwargs),
    )
    client = AsyncMongoClient(settings.mongo_uri)
    db = client[settings.mongo_db]
    archives = db["source_input_archives"]
    rows = db["source_input_rows"]
    try:
        initial_path = tmp_path / "snapshot.zip"
        initial_path.write_bytes(initial)
        await MirrorSourceInputs(MongoSourceInputRepository(archives, rows)).execute(
            LocalSourceInputReader(initial_path)
        )
        await archives.insert_many(
            [
                {
                    "artifact_id": f"fixture-{prior}",
                    "parser_version": "source-inputs-v1",
                    "dataset": "COTAHIST",
                    "year": prior,
                    "source_url": settings.b3_series_base_url,
                    "validation": "zip-crc-and-lossless-row-layout-v1",
                    "price_basis": "as_traded",
                    "member_counts": {},
                }
                for prior in range(1986, year)
            ]
        )
        assert await cli._run_sync_cotahist() == 0
        row_count = await rows.count_documents({})
        assert await cli._run_sync_cotahist() == 0
        assert await rows.count_documents({}) == row_count
        assert requests
        assert set(requests) == {f"COTAHIST_A{year}.ZIP"}
        assert not list((tmp_path / "installation").rglob("*.zip"))
        assert initial_path.read_bytes() == initial
        tape = MongoCotahistArchive(MongoSourceInputs(archives, rows))
        quote = (await tape.year(year))["PETR4"]
        assert quote.last_session == date(year, 7, 1)
        assert quote.last_close == Decimal("10")
    finally:
        await client.drop_database(db.name)
        await client.close()
