"""The whole-exchange ingestion universe includes companies with unusable FCA codes."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from smaug.analysis.domain.financials import SessionClose
from smaug.entrypoints import cli
from smaug.ingestion.infrastructure.archive_catalog import CvmArchiveCatalog
from smaug.portfolio.infrastructure import fca_placeholders
from smaug.portfolio.infrastructure.fca_placeholders import (
    OfficialRegistrant,
    OfficialSecurityCode,
    QuoteSeries,
)
from smaug.shared.config import Settings
from smaug.shared.errors import SourceNotFoundError, SourceTimeoutError
from tests.test_company_registry import _write_fca_zip

_CODES = {
    "BPAC3": ("BRBPACACNOR7", "ON      N2"),
    "BPAC5": ("BRBPACACNPA0", "PNA     N2"),
    "BPAC11": ("BRBPACUNT006", "UNT     N2"),
}


class _Quote:
    def __init__(self, isin: str, especi: str) -> None:
        self._identity = SimpleNamespace(isin=isin, especi=especi)

    def session_closes(self) -> tuple[SessionClose, ...]:
        return (SessionClose(session=date(2026, 2, 2), close=Decimal(1)),)

    def identity_at(self, _session: date) -> SimpleNamespace:
        return self._identity


class _Tape:
    missing = False

    def __init__(self, _inputs: object) -> None:
        pass

    async def preload(self) -> None:
        pass

    async def year(self, year: int) -> Mapping[str, QuoteSeries]:
        if self.missing:
            raise SourceNotFoundError(f"missing_mirrored_source:COTAHIST:{year}")
        return {code: _Quote(*identity) for code, identity in _CODES.items()}


class _B3:
    calls = 0
    failure: Exception | None = None

    def __init__(self, _resolver: object) -> None:
        pass

    async def resolve_by_cvm(
        self, cvm_code: str, *, cnpj: str | None = None
    ) -> OfficialRegistrant:
        type(self).calls += 1
        if self.failure is not None:
            raise self.failure
        return OfficialRegistrant(
            cvm_code=cvm_code,
            cnpj=cnpj,
            issuing_company="BPAC",
            security_codes=tuple(
                OfficialSecurityCode(code, isin) for code, (isin, _) in _CODES.items()
            ),
        )


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setattr(cli, "MongoCotahistArchive", _Tape)
    monkeypatch.setattr(cli, "_B3RegistrantAdapter", _B3)
    monkeypatch.setattr(_Tape, "missing", False)
    monkeypatch.setattr(_B3, "calls", 0)
    monkeypatch.setattr(_B3, "failure", None)
    companies = {"BTG": "30.306.294/0001-45", "OTHER": "11.111.111/0001-11"}
    _write_fca_zip(
        tmp_path,
        [
            {
                "CNPJ_Companhia": cnpj,
                "Versao": "1",
                "Nome_Empresarial": name,
                "Codigo_CVM": code,
                "Situacao_Registro_CVM": "Ativo",
            }
            for (name, cnpj), code in zip(
                companies.items(), ("22616", "9512"), strict=True
            )
        ],
        [
            {
                "CNPJ_Companhia": companies["BTG"],
                "Versao": "1",
                "Codigo_Negociacao": "000000",
                "Mercado": "Bolsa",
                "Data_Inicio_Listagem": "2026-01-02",
                "Valor_Mobiliario": "Units",
                "Composicao_BDR_Unit": "1 ON E 2 PNA",
            },
            {
                "CNPJ_Companhia": companies["OTHER"],
                "Versao": "1",
                "Codigo_Negociacao": "OTHR3",
                "Mercado": "Bolsa",
                "Valor_Mobiliario": "Ações Ordinárias",
            },
        ],
        year=2026,
    )
    return Settings(cvm_fca_year=2026, cvm_cache_dir=str(tmp_path))


async def _collected(
    settings: Settings, cache: cli.PlaceholderRecoveryCache
) -> dict[str, tuple[str, ...]]:
    async with httpx.AsyncClient() as http:
        companies = await cli._universe(
            settings,
            http,
            recoverer=cli._universe_placeholder_recoverer(
                settings,
                http,
                object(),  # type: ignore[arg-type]
                cache,
            ),
        )
    return {company.cd_cvm: company.tickers for company in companies}


async def test_whole_exchange_collects_a_company_with_an_unusable_fca_code(
    settings: Settings,
) -> None:
    assert await _collected(settings, {}) == {
        "22616": ("BPAC11", "BPAC3", "BPAC5"),
        "9512": ("OTHR3",),
    }


async def test_batches_share_one_recovery(settings: Settings) -> None:
    cache: cli.PlaceholderRecoveryCache = {}

    first = await _collected(settings, cache)
    assert await _collected(settings, cache) == first
    assert _B3.calls == 1


@pytest.mark.parametrize("cause", ["b3", "tape"])
async def test_an_unverified_company_is_named_in_a_warning(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cause: str,
) -> None:
    monkeypatch.setattr(fca_placeholders, "_REGISTRANT_ATTEMPTS", 1)
    monkeypatch.setattr(_Tape, "missing", cause == "tape")
    if cause == "b3":
        monkeypatch.setattr(_B3, "failure", SourceTimeoutError("read timeout"))

    with caplog.at_level(logging.WARNING, logger="smaug.cli"):
        assert set(await _collected(settings, {})) == {"9512"}

    assert "BTG" in caplog.text


async def test_preparation_batches_receive_the_same_recovery_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[object] = []

    async def discover(_catalog: CvmArchiveCatalog) -> dict[str, tuple[int, ...]]:
        return dict.fromkeys(("DFP", "ITR", "FRE"), (2026,))

    async def ingest(*_args: object, **kwargs: object) -> int:
        received.append(kwargs["placeholder_recoveries"])
        return 0

    monkeypatch.setattr(CvmArchiveCatalog, "discover", discover)
    monkeypatch.setattr(cli, "_run_ingest", ingest)
    for step in await cli._source_preparation_steps():
        await step.execute()

    assert len(received) == 4
    assert all(cache is received[0] for cache in received)
