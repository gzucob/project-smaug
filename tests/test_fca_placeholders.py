"""Official FCA placeholder recovery: class, window and collision gates."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from smaug.analysis.domain.financials import SessionClose
from smaug.ingestion.infrastructure.b3_listed_company import (
    B3CompanyResolutionError,
)
from smaug.portfolio.domain.company import CompanyIdentity, InstrumentKind
from smaug.portfolio.domain.fca_placeholders import (
    OFFICIAL_B3_RECOVERY_EVIDENCE,
    FcaCodeIssue,
    FcaPlaceholderRow,
    FcaRecoveryStatus,
)
from smaug.portfolio.domain.share_classes import (
    PerShareClass,
    ShareClass,
    ShareClassMapping,
    ShareClassMappingReason,
    ShareClassMappingStatus,
    ShareKind,
    TickerCodeEvidence,
    UnitComponent,
    mapping_for_share_class,
    share_class_id,
)
from smaug.portfolio.infrastructure.cvm_registry import CvmCompanyRegistry
from smaug.portfolio.infrastructure.fca_placeholders import (
    FcaPlaceholderRecovery,
    OfficialRegistrant,
    OfficialSecurityCode,
    QuoteClose,
    QuoteIdentity,
    QuoteSeries,
)
from smaug.shared.errors import (
    SourceNotFoundError,
    SourceTimeoutError,
    SourceUnexpectedStatusError,
)


@dataclass(frozen=True)
class _Identity:
    isin: str
    especi: str


class _Quote:
    def __init__(self, session: date, *, isin: str, especi: str) -> None:
        self._close = SessionClose(session=session, close=Decimal(1))
        self._identity = _Identity(isin=isin, especi=especi)

    def session_closes(self) -> Sequence[QuoteClose]:
        return (self._close,)

    def identity_at(self, _session: date) -> QuoteIdentity:
        return self._identity


class _PriceOnlyQuote:
    def __init__(self, session: date) -> None:
        self._close = SessionClose(session=session, close=Decimal(1))

    def session_closes(self) -> Sequence[QuoteClose]:
        return (self._close,)

    def identity_at(self, _session: date) -> QuoteIdentity | None:
        return None


class _Archive:
    def __init__(self, quotes: Mapping[str, QuoteSeries]) -> None:
        self._quotes = quotes

    async def year(self, _year: int) -> Mapping[str, QuoteSeries]:
        return self._quotes


class _YearArchive:
    def __init__(self, quotes: Mapping[int, Mapping[str, QuoteSeries]]) -> None:
        self._quotes = quotes
        self.requested_years: list[int] = []

    async def year(self, year: int) -> Mapping[str, QuoteSeries]:
        self.requested_years.append(year)
        return self._quotes.get(year, {})


class _Resolver:
    def __init__(self, company: OfficialRegistrant | Exception) -> None:
        self._company = company

    async def resolve_by_cvm(
        self, _cvm: str, *, cnpj: str | None = None
    ) -> OfficialRegistrant:
        if isinstance(self._company, Exception):
            raise self._company
        assert cnpj is not None
        assert self._company.cnpj == cnpj
        return self._company


def _row(
    *,
    number: int,
    cnpj: str,
    code: str,
    kind: InstrumentKind,
    per_share_class: PerShareClass | None = None,
    components: tuple[UnitComponent, ...] = (),
    market: str = "Bolsa",
    venue: str = "B3",
) -> FcaPlaceholderRow:
    return FcaPlaceholderRow(
        row_number=number,
        cnpj=cnpj,
        cd_cvm="123",
        denom="TEST S.A.",
        raw_code=code,
        code_issue=FcaCodeIssue.BLANK if not code else FcaCodeIssue.MALFORMED,
        instrument_kind=kind,
        instrument_type=(
            "Units" if kind is InstrumentKind.UNIT else "Ações Ordinárias"
        ),
        market=market,
        venue=venue,
        listed_since=date(2026, 1, 1),
        per_share_class=per_share_class,
        unit_components=components,
        shares_per_unit=sum(component.quantity for component in components) or None,
    )


def _listed_class_identity(
    ticker: str,
    cnpj: str,
    *,
    kind: ShareKind = ShareKind.COMMON,
) -> CompanyIdentity:
    share_class = ShareClass(ticker, kind)
    return CompanyIdentity(
        ticker=ticker,
        cd_cvm="123",
        cnpj=cnpj,
        denom="TEST S.A.",
        cvm_sector="Diversos",
        situation="Ativo",
        instrument_kind=(
            InstrumentKind.COMMON_SHARE
            if kind is ShareKind.COMMON
            else InstrumentKind.PREFERRED_SHARE
        ),
        instrument_type=(
            "Ações Ordinárias" if kind is ShareKind.COMMON else "Ações Preferenciais"
        ),
        market="Bolsa",
        venue="B3",
        share_classes=(share_class,),
        share_class_mappings=(
            mapping_for_share_class(
                cnpj,
                share_class,
                code_evidence=(TickerCodeEvidence(ticker),),
            ),
        ),
    )


async def test_unit_uses_official_codes_and_cotahist_class_evidence() -> None:
    company = OfficialRegistrant(
        cvm_code="123",
        cnpj="12.000.000/0001-00",
        issuing_company="BPAC",
        security_codes=(
            OfficialSecurityCode("BPAC11", "BRBPACUNT006"),
            OfficialSecurityCode("BPAC3", "BRBPACACNOR7"),
            OfficialSecurityCode("BPAC5", "BRBPACNPA0"),
        ),
    )
    archive = _Archive(
        {
            code: _Quote(date(2026, 2, 2), isin=isin, especi=especi)
            for code, isin, especi in (
                ("BPAC3", "BRBPACACNOR7", "ON"),
                ("BPAC5", "BRBPACNPA0", "PNA"),
                ("BPAC11", "BRBPACUNT006", "UNT"),
            )
        }
    )
    row = _row(
        number=2,
        cnpj=company.cnpj or "",
        code="000000",
        kind=InstrumentKind.UNIT,
        components=(
            UnitComponent(1, PerShareClass.ORDINARY),
            UnitComponent(2, PerShareClass.PREFERRED_A),
        ),
    )

    result = await FcaPlaceholderRecovery(
        _Resolver(company), archive, snapshot_year=2026, today=date(2026, 8, 1)
    ).recover((row,))

    assert result.report.recovered[0].recovered_codes == ("BPAC11", "BPAC3", "BPAC5")
    assert {identity.ticker for identity in result.identities} == {
        "BPAC3",
        "BPAC5",
        "BPAC11",
    }
    unit = next(
        identity for identity in result.identities if identity.ticker == "BPAC11"
    )
    assert {component.symbol for component in unit.unit_components} == {
        "BPAC3",
        "BPAC5",
    }
    assert unit.market == "Bolsa"
    assert unit.venue == "B3"
    assert {
        "b3.get_detail",
        "b3.listed_supplement",
        "b3.cotahist",
    }.issubset(unit.listing_evidence)


async def test_proven_b3_class_overrides_unusable_fca_code_for_same_class(
    tmp_path: Path,
) -> None:
    cnpj = "03.853.896/0001-40"
    company = OfficialRegistrant(
        cvm_code="123",
        cnpj=cnpj,
        issuing_company="MBRF",
        security_codes=(OfficialSecurityCode("MBRF3", "BRMBRFACNOR0"),),
    )
    row = _row(
        number=158,
        cnpj=cnpj,
        code="ADR",
        kind=InstrumentKind.COMMON_SHARE,
        per_share_class=PerShareClass.ORDINARY,
    )
    recovered = await FcaPlaceholderRecovery(
        _Resolver(company),
        _Archive({"MBRF3": _Quote(date(2026, 2, 2), isin="BRMBRFACNOR0", especi="ON")}),
        snapshot_year=2026,
        today=date(2026, 8, 1),
    ).recover((row,))

    async with httpx.AsyncClient() as http:
        registry = CvmCompanyRegistry(http, year=2026, cache_dir=str(tmp_path))
        merged, _ = registry._merge_placeholder_result(
            {"ADR": _listed_class_identity("ADR", cnpj)},
            recovered,
            placeholder_rows=(row,),
        )

    mapping = merged["MBRF3"].share_class_mappings[0]
    assert merged["MBRF3"].share_classes == (ShareClass("MBRF3", ShareKind.COMMON),)
    assert mapping.status is ShareClassMappingStatus.RESOLVED
    assert mapping.symbol == "MBRF3"
    assert mapping.resolution_reason is ShareClassMappingReason.B3_CODE_PRECEDENCE
    assert set(OFFICIAL_B3_RECOVERY_EVIDENCE).issubset(mapping.evidence)
    assert {(item.symbol, item.source) for item in mapping.code_evidence} == {
        ("ADR", "cvm_fca"),
        ("MBRF3", "b3_get_detail"),
    }


async def test_proven_b3_unit_codes_fill_fca_components_without_codes(
    tmp_path: Path,
) -> None:
    cnpj = "30.306.294/0001-45"
    company = OfficialRegistrant(
        cvm_code="123",
        cnpj=cnpj,
        issuing_company="BPAC",
        security_codes=(
            OfficialSecurityCode("BPAC11", "BRBPACUNT006"),
            OfficialSecurityCode("BPAC3", "BRBPACACNOR7"),
            OfficialSecurityCode("BPAC5", "BRBPACNPA0"),
        ),
    )
    components = (
        UnitComponent(1, PerShareClass.ORDINARY),
        UnitComponent(2, PerShareClass.PREFERRED_A),
    )
    row = _row(
        number=567,
        cnpj=cnpj,
        code="000000",
        kind=InstrumentKind.UNIT,
        components=components,
    )
    recovered = await FcaPlaceholderRecovery(
        _Resolver(company),
        _Archive(
            {
                "BPAC3": _Quote(date(2026, 2, 2), isin="BRBPACACNOR7", especi="ON"),
                "BPAC5": _Quote(date(2026, 2, 2), isin="BRBPACNPA0", especi="PNA"),
                "BPAC11": _Quote(date(2026, 2, 2), isin="BRBPACUNT006", especi="UNT"),
            }
        ),
        snapshot_year=2026,
        today=date(2026, 8, 1),
    ).recover((row,))
    current = CompanyIdentity(
        ticker="000000",
        cd_cvm="123",
        cnpj=cnpj,
        denom="TEST S.A.",
        cvm_sector="Diversos",
        situation="Ativo",
        instrument_kind=InstrumentKind.UNIT,
        instrument_type="Units",
        market="Bolsa",
        venue="B3",
        shares_per_unit=3,
        unit_components=components,
        share_class_mappings=tuple(
            ShareClassMapping(
                class_id=share_class_id(cnpj, component.per_share_class),
                symbol=None,
                kind=(
                    ShareKind.COMMON
                    if component.per_share_class is PerShareClass.ORDINARY
                    else ShareKind.PREFERRED
                ),
                per_share_class=component.per_share_class,
                status=ShareClassMappingStatus.UNRESOLVED,
                resolution_reason=ShareClassMappingReason.MISSING_COMPONENT_CODE,
                evidence=("cvm_fca.ambiguous_share_class",),
            )
            for component in components
        ),
    )

    async with httpx.AsyncClient() as http:
        registry = CvmCompanyRegistry(http, year=2026, cache_dir=str(tmp_path))
        merged, _ = registry._merge_placeholder_result(
            {"000000": current}, recovered, placeholder_rows=(row,)
        )

    unit = merged["BPAC11"]
    assert unit.unit_components == (
        UnitComponent(1, PerShareClass.ORDINARY, "BPAC3"),
        UnitComponent(2, PerShareClass.PREFERRED_A, "BPAC5"),
    )
    assert {item.symbol for item in unit.share_classes} == {"BPAC3", "BPAC5"}
    assert all(
        mapping.status is ShareClassMappingStatus.RESOLVED
        and mapping.resolution_reason is ShareClassMappingReason.B3_CODE_PRECEDENCE
        for mapping in unit.share_class_mappings
    )


async def test_valid_conflicting_fca_code_blocks_b3_precedence(tmp_path: Path) -> None:
    cnpj = "12.000.000/0001-00"
    company = OfficialRegistrant(
        cvm_code="123",
        cnpj=cnpj,
        issuing_company="ABCD",
        security_codes=(OfficialSecurityCode("ABCD3", "BRABCDACNOR0"),),
    )
    row = _row(
        number=2,
        cnpj=cnpj,
        code="",
        kind=InstrumentKind.COMMON_SHARE,
        per_share_class=PerShareClass.ORDINARY,
    )
    recovered = await FcaPlaceholderRecovery(
        _Resolver(company),
        _Archive({"ABCD3": _Quote(date(2026, 2, 2), isin="BRABCDACNOR0", especi="ON")}),
        snapshot_year=2026,
        today=date(2026, 8, 1),
    ).recover((row,))

    async with httpx.AsyncClient() as http:
        registry = CvmCompanyRegistry(http, year=2026, cache_dir=str(tmp_path))
        merged, _ = registry._merge_placeholder_result(
            {"ABCE3": _listed_class_identity("ABCE3", cnpj)},
            recovered,
            placeholder_rows=(row,),
        )

    mapping = merged["ABCD3"].share_class_mappings[0]
    assert mapping.status is ShareClassMappingStatus.UNRESOLVED
    assert mapping.symbol is None
    assert mapping.resolution_reason is ShareClassMappingReason.CONFLICTING_FCA_CODES
    assert merged["ABCD3"].share_classes == ()


async def test_fca_code_shape_conflicting_with_filed_class_stays_unresolved(
    tmp_path: Path,
) -> None:
    cnpj = "08.902.291/0001-15"
    company = OfficialRegistrant(
        cvm_code="123",
        cnpj=cnpj,
        issuing_company="CMIN",
        security_codes=(OfficialSecurityCode("CMIN3", "BRCMINACNOR2"),),
    )
    row = _row(
        number=301,
        cnpj=cnpj,
        code="CMI-5",
        kind=InstrumentKind.COMMON_SHARE,
        per_share_class=PerShareClass.ORDINARY,
    )
    recovered = await FcaPlaceholderRecovery(
        _Resolver(company),
        _Archive({"CMIN3": _Quote(date(2026, 2, 2), isin="BRCMINACNOR2", especi="ON")}),
        snapshot_year=2026,
        today=date(2026, 8, 1),
    ).recover((row,))

    async with httpx.AsyncClient() as http:
        registry = CvmCompanyRegistry(http, year=2026, cache_dir=str(tmp_path))
        merged, _ = registry._merge_placeholder_result(
            {"CMI-5": _listed_class_identity("CMI-5", cnpj)},
            recovered,
            placeholder_rows=(row,),
        )

    mapping = merged["CMIN3"].share_class_mappings[0]
    assert mapping.status is ShareClassMappingStatus.UNRESOLVED
    assert mapping.symbol is None
    assert mapping.resolution_reason is ShareClassMappingReason.FCA_CODE_CLASS_CONFLICT
    assert merged["CMIN3"].share_classes == ()


async def test_numeric_fca_code_on_ordinary_share_yields_to_proven_b3_class(
    tmp_path: Path,
) -> None:
    cnpj = "08.902.291/0001-15"
    company = OfficialRegistrant(
        cvm_code="123",
        cnpj=cnpj,
        issuing_company="CMIN",
        security_codes=(OfficialSecurityCode("CMIN3", "BRCMINACNOR2"),),
    )
    row = _row(
        number=301,
        cnpj=cnpj,
        code="25585",
        kind=InstrumentKind.COMMON_SHARE,
        per_share_class=PerShareClass.ORDINARY,
    )
    recovered = await FcaPlaceholderRecovery(
        _Resolver(company),
        _Archive({"CMIN3": _Quote(date(2026, 2, 2), isin="BRCMINACNOR2", especi="ON")}),
        snapshot_year=2026,
        today=date(2026, 8, 1),
    ).recover((row,))

    async with httpx.AsyncClient() as http:
        registry = CvmCompanyRegistry(http, year=2026, cache_dir=str(tmp_path))
        merged, _ = registry._merge_placeholder_result(
            {"25585": _listed_class_identity("25585", cnpj)},
            recovered,
            placeholder_rows=(row,),
        )

    mapping = merged["CMIN3"].share_class_mappings[0]
    assert merged["CMIN3"].share_classes == (ShareClass("CMIN3", ShareKind.COMMON),)
    assert len(merged["CMIN3"].share_class_mappings) == 1
    assert mapping.status is ShareClassMappingStatus.RESOLVED
    assert mapping.symbol == "CMIN3"
    assert mapping.resolution_reason is ShareClassMappingReason.B3_CODE_PRECEDENCE
    assert {(item.symbol, item.source) for item in mapping.code_evidence} == {
        ("25585", "cvm_fca"),
        ("CMIN3", "b3_get_detail"),
    }


def test_numeric_fca_code_names_no_preferred_subclass() -> None:
    assert (
        ShareClass("25585", ShareKind.PREFERRED).per_share_class
        is PerShareClass.PREFERRED
    )
    assert (
        ShareClass("ABCD5", ShareKind.PREFERRED).per_share_class
        is PerShareClass.PREFERRED_A
    )


async def test_non_unit_selects_the_class_matching_the_fca_label() -> None:
    company = OfficialRegistrant(
        cvm_code="123",
        cnpj="12.000.000/0001-00",
        issuing_company="ABCD",
        security_codes=(
            OfficialSecurityCode("ABCD3", "BRABCDACNOR0"),
            OfficialSecurityCode("ABCD5", "BRABCDNPA0"),
        ),
    )
    row = _row(
        number=2,
        cnpj=company.cnpj or "",
        code="",
        kind=InstrumentKind.COMMON_SHARE,
        per_share_class=PerShareClass.ORDINARY,
    )
    result = await FcaPlaceholderRecovery(
        _Resolver(company),
        _Archive({"ABCD3": _Quote(date(2026, 2, 2), isin="BRABCDACNOR0", especi="ON")}),
        snapshot_year=2026,
        today=date(2026, 8, 1),
    ).recover((row,))

    assert result.report.recovered[0].recovered_codes == ("ABCD3",)


async def test_preferred_without_subclass_evidence_stays_ambiguous() -> None:
    company = OfficialRegistrant(
        cvm_code="123",
        cnpj="12.000.000/0001-00",
        issuing_company="ABCD",
        security_codes=(
            OfficialSecurityCode("ABCD4", "BRABCDPN0"),
            OfficialSecurityCode("ABCD5", "BRABCDPNA0"),
        ),
    )
    row = _row(
        number=2,
        cnpj=company.cnpj or "",
        code="000000",
        kind=InstrumentKind.PREFERRED_SHARE,
        per_share_class=PerShareClass.PREFERRED,
    )
    result = await FcaPlaceholderRecovery(
        _Resolver(company),
        _Archive(
            {
                "ABCD4": _Quote(date(2026, 2, 2), isin="BRABCDPN0", especi="PN"),
                "ABCD5": _Quote(date(2026, 2, 2), isin="BRABCDPNA0", especi="PNA"),
            }
        ),
        snapshot_year=2026,
        today=date(2026, 8, 1),
    ).recover((row,))

    assert result.report.unresolved[0].reason == "ambiguous-cotahist-code"
    assert result.identities == ()


async def test_reused_official_code_is_rejected_for_both_registrants() -> None:
    code = OfficialSecurityCode("ABCD3", "BRABCDACNOR0")
    first = OfficialRegistrant("123", "12.000.000/0001-00", "REUS", (code,))
    second = OfficialRegistrant("456", "45.000.000/0001-00", "REUS", (code,))

    class _TwoRegistrants(_Resolver):
        async def resolve_by_cvm(
            self, cvm: str, *, cnpj: str | None = None
        ) -> OfficialRegistrant:
            return first if cvm == "123" else second

    rows: tuple[FcaPlaceholderRow, ...] = (
        _row(
            number=2,
            cnpj=first.cnpj or "",
            code="",
            kind=InstrumentKind.COMMON_SHARE,
            per_share_class=PerShareClass.ORDINARY,
        ),
        _row(
            number=3,
            cnpj=second.cnpj or "",
            code="",
            kind=InstrumentKind.COMMON_SHARE,
            per_share_class=PerShareClass.ORDINARY,
        ),
    )
    rows = tuple(
        row if row.row_number == 2 else replace(row, cd_cvm="456") for row in rows
    )
    result = await FcaPlaceholderRecovery(
        _TwoRegistrants(first),
        _Archive({"ABCD3": _Quote(date(2026, 2, 2), isin="BRABCDACNOR0", especi="ON")}),
        snapshot_year=2026,
        today=date(2026, 8, 1),
    ).recover(rows)

    assert all(
        finding.status is FcaRecoveryStatus.UNRESOLVED
        for finding in result.report.findings
    )
    assert all(
        finding.reason == "b3-code-collision" for finding in result.report.findings
    )
    assert result.identities == ()


async def test_b3_endpoint_failure_is_an_explicit_unresolved_finding() -> None:
    row = _row(
        number=2,
        cnpj="12.000.000/0001-00",
        code="",
        kind=InstrumentKind.COMMON_SHARE,
        per_share_class=PerShareClass.ORDINARY,
    )
    failure = B3CompanyResolutionError("coverage-established", "endpoint down")
    result = await FcaPlaceholderRecovery(
        _Resolver(failure), _Archive({}), snapshot_year=2026
    ).recover((row,))

    assert result.report.unresolved[0].reason == "b3-coverage-established"
    assert "endpoint down" in (result.report.unresolved[0].detail or "")


async def test_b3_quotation_date_fills_a_missing_fca_listing_start() -> None:
    company = OfficialRegistrant(
        cvm_code="123",
        cnpj="12.000.000/0001-00",
        issuing_company="ABCD",
        security_codes=(OfficialSecurityCode("ABCD3", "BRABCDACNOR0"),),
        quotation_date=date(2012, 4, 26),
    )
    archive = _YearArchive(
        {2012: {"ABCD3": _Quote(date(2012, 5, 2), isin="BRABCDACNOR0", especi="ON")}}
    )
    row = replace(
        _row(
            number=2,
            cnpj=company.cnpj or "",
            code="",
            kind=InstrumentKind.COMMON_SHARE,
            per_share_class=PerShareClass.ORDINARY,
        ),
        listed_since=None,
    )

    result = await FcaPlaceholderRecovery(
        _Resolver(company), archive, snapshot_year=2026, today=date(2026, 8, 1)
    ).recover((row,))

    assert result.report.recovered[0].recovered_codes == ("ABCD3",)
    assert 2012 in archive.requested_years


async def test_price_without_cotahist_identity_is_not_recovered() -> None:
    company = OfficialRegistrant(
        cvm_code="123",
        cnpj="12.000.000/0001-00",
        issuing_company="ABCD",
        security_codes=(OfficialSecurityCode("ABCD3", "BRABCDACNOR0"),),
    )
    row = _row(
        number=2,
        cnpj=company.cnpj or "",
        code="",
        kind=InstrumentKind.COMMON_SHARE,
        per_share_class=PerShareClass.ORDINARY,
    )

    for quote in (
        _PriceOnlyQuote(date(2026, 2, 2)),
        _Quote(date(2026, 2, 2), isin="", especi=""),
    ):
        result = await FcaPlaceholderRecovery(
            _Resolver(company), _Archive({"ABCD3": quote}), snapshot_year=2026
        ).recover((row,))

        finding = result.report.unresolved[0]
        assert finding.reason == "cotahist-identity-missing"
        assert finding.observed_codes == ("ABCD3",)
        assert result.identities == ()


async def test_recovered_class_is_merged_with_valid_classes_for_the_cnpj(
    tmp_path: Path,
) -> None:
    cnpj = "03.303.999/0001-36"
    company = OfficialRegistrant(
        cvm_code="18597",
        cnpj=cnpj,
        issuing_company="DTCY",
        security_codes=(OfficialSecurityCode("DTCY4", "BRDTCYACNOR0"),),
    )
    row = _row(
        number=2,
        cnpj=cnpj,
        code="",
        kind=InstrumentKind.PREFERRED_SHARE,
        per_share_class=PerShareClass.PREFERRED,
    )
    recovered = await FcaPlaceholderRecovery(
        _Resolver(company),
        _Archive({"DTCY4": _Quote(date(2026, 2, 2), isin="BRDTCYACNOR0", especi="PN")}),
        snapshot_year=2026,
        today=date(2026, 8, 1),
    ).recover((row,))
    valid = CompanyIdentity(
        ticker="DTCY3",
        cd_cvm="18597",
        cnpj=cnpj,
        denom="DTCY S.A.",
        cvm_sector="Diversos",
        situation="Ativo",
        instrument_kind=InstrumentKind.COMMON_SHARE,
        instrument_type="Ações Ordinárias",
        share_classes=(ShareClass("DTCY3", ShareKind.COMMON),),
        share_class_mappings=(
            mapping_for_share_class(cnpj, ShareClass("DTCY3", ShareKind.COMMON)),
        ),
    )

    # The merge is intentionally exercised at the registry boundary, where
    # valid FCA rows and recovered placeholder rows become one cap universe.
    async with httpx.AsyncClient() as http:
        registry = CvmCompanyRegistry(http, year=2026, cache_dir=str(tmp_path))
        merged, _ = registry._merge_placeholder_result(
            {"DTCY3": valid}, recovered, placeholder_rows=(row,)
        )
    dtcy3 = merged["DTCY3"]
    dtcy4 = merged["DTCY4"]
    assert {item.symbol for item in dtcy3.share_classes} == {"DTCY3", "DTCY4"}
    assert {item.symbol for item in dtcy4.share_classes} == {"DTCY3", "DTCY4"}
    assert {item.symbol for item in dtcy3.share_class_mappings if item.symbol} == {
        "DTCY3",
        "DTCY4",
    }


def _ordinary_company() -> OfficialRegistrant:
    return OfficialRegistrant(
        cvm_code="123",
        cnpj="12.000.000/0001-00",
        issuing_company="ABCD",
        security_codes=(OfficialSecurityCode("ABCD3", "BRABCDACNOR0"),),
    )


def _ordinary_row() -> FcaPlaceholderRow:
    return _row(
        number=2,
        cnpj="12.000.000/0001-00",
        code="4030",
        kind=InstrumentKind.COMMON_SHARE,
        per_share_class=PerShareClass.ORDINARY,
    )


async def test_listing_older_than_the_tape_is_read_from_the_first_published_year() -> (
    None
):
    class _PublishedYears(_YearArchive):
        async def year(self, year: int) -> Mapping[str, QuoteSeries]:
            if year < 1986:
                raise SourceNotFoundError(f"missing_mirrored_source:COTAHIST:{year}")
            return await super().year(year)

    archive = _PublishedYears(
        {2026: {"ABCD3": _Quote(date(2026, 2, 2), isin="BRABCDACNOR0", especi="ON")}}
    )
    result = await FcaPlaceholderRecovery(
        _Resolver(_ordinary_company()),
        archive,
        snapshot_year=2026,
        today=date(2026, 8, 1),
    ).recover((replace(_ordinary_row(), listed_since=date(1973, 7, 9)),))

    assert result.report.recovered[0].recovered_codes == ("ABCD3",)
    assert result.report.recovered[0].window_start == date(1973, 7, 9)
    assert archive.requested_years[0] == 1986


async def test_listing_that_ended_before_the_tape_reads_no_year() -> None:
    archive = _YearArchive({})
    result = await FcaPlaceholderRecovery(
        _Resolver(_ordinary_company()), archive, snapshot_year=2026
    ).recover(
        (
            replace(
                _ordinary_row(),
                listed_since=date(1973, 7, 9),
                trading_ended=date(1980, 1, 1),
            ),
        )
    )

    assert result.report.unresolved[0].reason == "code-not-observed-in-cotahist"
    assert archive.requested_years == []


@pytest.mark.parametrize(
    ("failure", "failures", "attempts", "recovered"),
    [
        (SourceTimeoutError("read timeout"), 2, 3, True),
        (SourceUnexpectedStatusError(503, "unavailable"), 1, 2, True),
        (SourceTimeoutError("read timeout"), 9, 3, False),
        (SourceUnexpectedStatusError(400, "bad request"), 9, 1, False),
        (B3CompanyResolutionError("coverage-established", "unlisted"), 9, 1, False),
    ],
)
async def test_only_transient_registrant_failures_are_retried(
    failure: Exception, failures: int, attempts: int, recovered: bool
) -> None:
    calls = 0
    waits: list[float] = []

    class _Flaky(_Resolver):
        async def resolve_by_cvm(
            self, cvm: str, *, cnpj: str | None = None
        ) -> OfficialRegistrant:
            nonlocal calls
            calls += 1
            if calls <= failures:
                raise failure
            return await super().resolve_by_cvm(cvm, cnpj=cnpj)

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    result = await FcaPlaceholderRecovery(
        _Flaky(_ordinary_company()),
        _Archive({"ABCD3": _Quote(date(2026, 2, 2), isin="BRABCDACNOR0", especi="ON")}),
        snapshot_year=2026,
        today=date(2026, 8, 1),
        sleep=sleep,
    ).recover((_ordinary_row(),))

    assert calls == attempts
    assert len(waits) == attempts - 1
    assert bool(result.identities) is recovered
