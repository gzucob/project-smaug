"""PostgreSQL implementation of ``AnalysisRepository`` (async SQLAlchemy)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, NamedTuple, cast

from sqlalchemy import and_, case, delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import Insert, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import ColumnElement

from smaug.analysis.domain.entities import (
    VIEW_CLOSED_YEAR,
    VIEW_TTM,
    AnalysisView,
    PruneResult,
    TickerAnalysis,
)
from smaug.analysis.domain.financials import (
    AccountingRegime,
    B3CapitalEventEvidence,
    B3CapitalEventReconciliation,
    CapitalActionEvidence,
    CapitalComposition,
    ClassMarketValue,
    Cpc41AccountEvidence,
    Cpc41EvidenceStatus,
    Cpc41PeriodProvenance,
    Cpc41SelectionStatus,
    Cpc41WindowProvenance,
    DebtBlocker,
    DebtCoverageEvidence,
    DebtEvidenceSnapshot,
    DebtIdentityStatus,
    DebtInstrument,
    DebtLineEvidence,
    DebtLineRole,
    IncomeStatementSummary,
    RegimeSource,
    ShareCountProvenance,
    ShareCounts,
    SourceAccountEvidence,
    SourceAccountRef,
    SourceAccountStatus,
)
from smaug.analysis.domain.governance import Governance
from smaug.analysis.domain.indicators import (
    CALCULATION_CONTRACT_VERSION,
    RETIRED_SECTOR_INDICATORS,
    Indicators,
    NullReason,
    is_retired_sector_input,
)
from smaug.analysis.domain.outcomes import (
    AnalysisOutcome,
    AnalysisStatus,
    NoAnalysisReason,
)
from smaug.analysis.domain.ports import AnalysisStorageScope
from smaug.analysis.infrastructure.sqlalchemy_models import (
    AnalysisOutcomeRow,
    TickerAnalysisRow,
)
from smaug.portfolio.domain.share_classes import (
    EconomicRightsStatus,
    PerShareClass,
    ShareClassMapping,
    ShareClassMappingReason,
    ShareClassMappingStatus,
    ShareKind,
    TickerCodeEvidence,
)
from smaug.portfolio.domain.taxonomy import Classification


def _debt_evidence_to_json(
    evidence: DebtCoverageEvidence | None,
) -> dict[str, Any] | None:
    if evidence is None:
        return None

    def line_to_json(line: DebtLineEvidence) -> dict[str, Any]:
        return {
            "code": line.code,
            "name": line.name,
            "value": None if line.value is None else str(line.value),
            "role": line.role.value,
            "reason": None if line.reason is None else line.reason.value,
            "instrument": line.instrument.value,
            "classification": line.classification.value,
        }

    return {
        "regime": evidence.regime.value,
        "regime_source": evidence.regime_source.value,
        "identity_status": evidence.identity_status.value,
        "used_lines": [line_to_json(line) for line in evidence.used_lines],
        "excluded_lines": [line_to_json(line) for line in evidence.excluded_lines],
        "included_instruments": list(evidence.included_instruments),
        "primary_blocker": (
            None if evidence.primary_blocker is None else evidence.primary_blocker.value
        ),
        "secondary_blockers": [
            blocker.value for blocker in evidence.secondary_blockers
        ],
    }


def _debt_evidence_from_json(value: object) -> DebtCoverageEvidence | None:
    if not isinstance(value, Mapping):
        return None
    try:
        regime = AccountingRegime(str(value["regime"]))
        regime_source = RegimeSource(str(value["regime_source"]))
    except (KeyError, ValueError, TypeError):
        return None

    def blocker(raw: object) -> DebtBlocker:
        try:
            return DebtBlocker(str(raw))
        except (ValueError, TypeError):
            return DebtBlocker.UNKNOWN

    def instrument(raw: object) -> DebtInstrument:
        try:
            return DebtInstrument(str(raw))
        except (ValueError, TypeError):
            return DebtInstrument.OTHER

    def line(raw: object) -> DebtLineEvidence | None:
        if not isinstance(raw, Mapping):
            return None
        try:
            raw_value = raw.get("value")
            parsed_value = None if raw_value is None else Decimal(str(raw_value))
            return DebtLineEvidence(
                code=str(raw.get("code", "")),
                name=str(raw.get("name", "")),
                value=parsed_value,
                role=DebtLineRole(str(raw.get("role", ""))),
                reason=(
                    None if raw.get("reason") is None else blocker(raw.get("reason"))
                ),
                instrument=instrument(raw.get("instrument")),
            )
        except (InvalidOperation, ValueError, TypeError):
            return None

    used_lines = tuple(
        parsed
        for raw in value.get("used_lines", [])
        if (parsed := line(raw)) is not None
    )
    excluded_lines = tuple(
        parsed
        for raw in value.get("excluded_lines", [])
        if (parsed := line(raw)) is not None
    )
    instruments = value.get("included_instruments", [])
    included_instruments = (
        tuple(str(item) for item in instruments)
        if isinstance(instruments, (list, tuple))
        else ()
    )
    raw_secondary = value.get("secondary_blockers", [])
    secondary_blockers = (
        tuple(blocker(item) for item in raw_secondary)
        if isinstance(raw_secondary, (list, tuple))
        else ()
    )
    raw_identity = value.get("identity_status")
    try:
        identity_status = (
            DebtIdentityStatus(str(raw_identity))
            if raw_identity is not None
            else DebtIdentityStatus.UNKNOWN
        )
    except (ValueError, TypeError):
        identity_status = DebtIdentityStatus.UNKNOWN
    raw_primary = value.get("primary_blocker")
    return DebtCoverageEvidence(
        regime=regime,
        regime_source=regime_source,
        identity_status=identity_status,
        used_lines=used_lines,
        excluded_lines=excluded_lines,
        included_instruments=included_instruments,
        primary_blocker=None if raw_primary is None else blocker(raw_primary),
        secondary_blockers=secondary_blockers,
    )


def _source_account_evidence_to_json(
    evidence: tuple[SourceAccountEvidence, ...],
) -> list[dict[str, Any]]:
    """Serialize source lineage without losing Decimal precision."""
    return [
        {
            "field": item.field,
            "statement": item.statement,
            "status": item.status.value,
            "expected": list(item.expected),
            "found": [
                {
                    "code": ref.code,
                    "name": ref.name,
                    "value": None if ref.value is None else str(ref.value),
                    "column": ref.column,
                }
                for ref in item.found
            ],
            "parent_code": item.parent_code,
            "formula": item.formula,
            "dependencies": list(item.dependencies),
            "blocker": None if item.blocker is None else item.blocker.value,
            "consumer_indicators": list(item.consumer_indicators),
            "duplicates_discarded": item.duplicates_discarded,
        }
        for item in evidence
    ]


def _source_account_evidence_from_json(
    value: object,
) -> tuple[SourceAccountEvidence, ...]:
    if not isinstance(value, (list, tuple)):
        return ()

    def ref(raw: object) -> SourceAccountRef | None:
        if not isinstance(raw, Mapping):
            return None
        raw_value = raw.get("value")
        try:
            return SourceAccountRef(
                code=str(raw.get("code", "")),
                name=str(raw.get("name", "")),
                value=None if raw_value is None else Decimal(str(raw_value)),
                column=(None if raw.get("column") is None else str(raw.get("column"))),
            )
        except (InvalidOperation, ValueError, TypeError):
            return None

    parsed: list[SourceAccountEvidence] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            continue
        if is_retired_sector_input(str(raw.get("field", ""))):
            continue
        try:
            raw_status = raw.get("status")
            status = SourceAccountStatus(str(raw_status))
            raw_blocker = raw.get("blocker")
            blocker = None if raw_blocker is None else NullReason(str(raw_blocker))
        except (ValueError, TypeError):
            continue
        raw_expected = raw.get("expected", [])
        raw_dependencies = raw.get("dependencies", [])
        raw_consumers = raw.get("consumer_indicators", [])
        parsed.append(
            SourceAccountEvidence(
                field=str(raw.get("field", "")),
                statement=str(raw.get("statement", "")),
                status=status,
                expected=(
                    tuple(str(item) for item in raw_expected)
                    if isinstance(raw_expected, (list, tuple))
                    else ()
                ),
                found=tuple(
                    parsed_ref
                    for item in raw.get("found", [])
                    if (parsed_ref := ref(item)) is not None
                ),
                parent_code=(
                    None
                    if raw.get("parent_code") is None
                    else str(raw.get("parent_code"))
                ),
                formula=None if raw.get("formula") is None else str(raw.get("formula")),
                dependencies=(
                    tuple(str(item) for item in raw_dependencies)
                    if isinstance(raw_dependencies, (list, tuple))
                    else ()
                ),
                blocker=blocker,
                consumer_indicators=(
                    tuple(str(item) for item in raw_consumers)
                    if isinstance(raw_consumers, (list, tuple))
                    else ()
                ),
                duplicates_discarded=(
                    int(raw.get("duplicates_discarded", 0))
                    if isinstance(raw.get("duplicates_discarded", 0), int)
                    else 0
                ),
            )
        )
    return tuple(parsed)


def _income_statement_to_json(
    statement: IncomeStatementSummary | None,
) -> dict[str, str | None] | None:
    if statement is None:
        return None
    return {
        name: None if value is None else str(value)
        for name, value in (
            ("revenue", statement.revenue),
            ("costs", statement.costs),
            ("gross_profit", statement.gross_profit),
            ("operating_expenses", statement.operating_expenses),
            ("ebitda", statement.ebitda),
            ("dep_amort", statement.dep_amort),
            ("ebit", statement.ebit),
            ("income_tax_expense", statement.income_tax_expense),
            ("net_income_total", statement.net_income_total),
        )
    }


def _income_statement_from_json(value: object) -> IncomeStatementSummary | None:
    if not isinstance(value, Mapping):
        return None
    parsed: dict[str, Decimal | None] = {}
    for name in (
        "revenue",
        "costs",
        "gross_profit",
        "operating_expenses",
        "ebitda",
        "dep_amort",
        "ebit",
        "income_tax_expense",
        "net_income_total",
    ):
        raw = value.get(name)
        try:
            parsed[name] = None if raw is None else Decimal(str(raw))
        except (InvalidOperation, ValueError, TypeError):
            parsed[name] = None
    return IncomeStatementSummary(**parsed)


def _source_account_refs_to_json(
    refs: tuple[SourceAccountRef, ...],
) -> list[dict[str, str | None]]:
    return [
        {
            "code": item.code,
            "name": item.name,
            "value": None if item.value is None else str(item.value),
            "column": item.column,
        }
        for item in refs
    ]


def _source_account_refs_from_json(value: object) -> tuple[SourceAccountRef, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    parsed: list[SourceAccountRef] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            continue
        raw_value = raw.get("value")
        try:
            parsed.append(
                SourceAccountRef(
                    code=str(raw.get("code", "")),
                    name=str(raw.get("name", "")),
                    value=None if raw_value is None else Decimal(str(raw_value)),
                    column=(
                        None if raw.get("column") is None else str(raw.get("column"))
                    ),
                )
            )
        except (InvalidOperation, ValueError, TypeError):
            continue
    return tuple(parsed)


def _cpc41_window_provenance_to_json(
    provenance: Cpc41WindowProvenance | None,
) -> dict[str, Any] | None:
    """Serialize selected CPC 41 periods without losing Decimal precision."""
    if provenance is None:
        return None

    def account_to_json(account: Cpc41AccountEvidence) -> dict[str, Any]:
        return {
            "module": account.module,
            "code": account.code,
            "name": account.name,
            "selection_status": account.selection_status.value,
            "value": None if account.value is None else str(account.value),
            "basis": account.basis,
            "expected": account.expected,
        }

    def period_to_json(period: Cpc41PeriodProvenance) -> dict[str, Any]:
        return {
            "reference_date": period.reference_date.isoformat(),
            "disclosure_status": period.disclosure_status.value,
            "class_status": period.class_status.value,
            "multiplier_status": period.multiplier_status.value,
            "multiplier": None if period.multiplier is None else str(period.multiplier),
            "basic_weighted_shares": (
                None
                if period.basic_weighted_shares is None
                else str(period.basic_weighted_shares)
            ),
            "basic_weighted_shares_status": period.basic_weighted_shares_status.value,
            "diluted_weighted_shares": (
                None
                if period.diluted_weighted_shares is None
                else str(period.diluted_weighted_shares)
            ),
            "diluted_weighted_shares_status": (
                period.diluted_weighted_shares_status.value
            ),
            "basic_blocker": (
                None if period.basic_blocker is None else period.basic_blocker.value
            ),
            "diluted_blocker": (
                None if period.diluted_blocker is None else period.diluted_blocker.value
            ),
            "source_accounts": [
                account_to_json(account) for account in period.source_accounts
            ],
            "basic_disclosure_status": (
                None
                if period.basic_disclosure_status is None
                else period.basic_disclosure_status.value
            ),
            "diluted_disclosure_status": (
                None
                if period.diluted_disclosure_status is None
                else period.diluted_disclosure_status.value
            ),
            "basic_class_status": (
                None
                if period.basic_class_status is None
                else period.basic_class_status.value
            ),
            "diluted_class_status": (
                None
                if period.diluted_class_status is None
                else period.diluted_class_status.value
            ),
            "basic_multiplier_status": (
                None
                if period.basic_multiplier_status is None
                else period.basic_multiplier_status.value
            ),
            "diluted_multiplier_status": (
                None
                if period.diluted_multiplier_status is None
                else period.diluted_multiplier_status.value
            ),
        }

    return {
        "selected_periods": [
            period_to_json(period) for period in provenance.selected_periods
        ],
        "basic_blocker": (
            None if provenance.basic_blocker is None else provenance.basic_blocker.value
        ),
        "diluted_blocker": (
            None
            if provenance.diluted_blocker is None
            else provenance.diluted_blocker.value
        ),
    }


def _cpc41_window_provenance_from_json(
    value: object,
) -> Cpc41WindowProvenance | None:
    """Restore a CPC 41 window while degrading malformed legacy JSON safely."""
    if not isinstance(value, Mapping):
        return None

    def evidence_status(raw: object) -> Cpc41EvidenceStatus:
        if raw == "recoverable":
            # A short-lived pre-migration shape used this word for a filed
            # value. Read it as the source-semantic status without retaining
            # the misleading vocabulary in the domain contract.
            return Cpc41EvidenceStatus.AVAILABLE
        if raw is None:
            return Cpc41EvidenceStatus.ABSENT
        try:
            return Cpc41EvidenceStatus(str(raw))
        except (TypeError, ValueError):
            return Cpc41EvidenceStatus.AMBIGUOUS

    def evidence_status_or_none(raw: object) -> Cpc41EvidenceStatus | None:
        """Read basis-specific fields while preserving the legacy absence."""
        return None if raw is None else evidence_status(raw)

    def selection_status(raw: object) -> Cpc41SelectionStatus:
        if raw is None:
            return Cpc41SelectionStatus.ABSENT
        try:
            return Cpc41SelectionStatus(str(raw))
        except (TypeError, ValueError):
            return Cpc41SelectionStatus.AMBIGUOUS

    def blocker(raw: object) -> NullReason | None:
        if raw is None:
            return None
        try:
            return NullReason(str(raw))
        except (TypeError, ValueError):
            return None

    def parsed_date(raw: object) -> date | None:
        if raw is None:
            return None
        try:
            return date.fromisoformat(str(raw))
        except (TypeError, ValueError):
            return None

    def accounts(raw: object) -> tuple[Cpc41AccountEvidence, ...]:
        if not isinstance(raw, (list, tuple)):
            return ()
        parsed: list[Cpc41AccountEvidence] = []
        for item in raw:
            if not isinstance(item, Mapping):
                continue
            parsed.append(
                Cpc41AccountEvidence(
                    module=str(item.get("module", "")),
                    code=str(item.get("code", "")),
                    name=str(item.get("name", "")),
                    selection_status=selection_status(item.get("selection_status")),
                    value=_decimal(item.get("value")),
                    basis=None if item.get("basis") is None else str(item.get("basis")),
                    expected=item.get("expected") is True,
                )
            )
        return tuple(parsed)

    raw_periods = value.get("selected_periods", [])
    periods: list[Cpc41PeriodProvenance] = []
    if isinstance(raw_periods, (list, tuple)):
        for raw in raw_periods:
            if not isinstance(raw, Mapping):
                continue
            reference_date = parsed_date(raw.get("reference_date"))
            if reference_date is None:
                continue
            periods.append(
                Cpc41PeriodProvenance(
                    reference_date=reference_date,
                    disclosure_status=evidence_status(raw.get("disclosure_status")),
                    class_status=evidence_status(raw.get("class_status")),
                    multiplier_status=evidence_status(raw.get("multiplier_status")),
                    multiplier=_decimal(raw.get("multiplier")),
                    basic_weighted_shares=_decimal(raw.get("basic_weighted_shares")),
                    basic_weighted_shares_status=evidence_status(
                        raw.get("basic_weighted_shares_status")
                    ),
                    diluted_weighted_shares=_decimal(
                        raw.get("diluted_weighted_shares")
                    ),
                    diluted_weighted_shares_status=(
                        evidence_status(raw.get("diluted_weighted_shares_status"))
                    ),
                    basic_blocker=blocker(raw.get("basic_blocker")),
                    diluted_blocker=blocker(raw.get("diluted_blocker")),
                    source_accounts=accounts(raw.get("source_accounts")),
                    basic_disclosure_status=evidence_status_or_none(
                        raw.get("basic_disclosure_status")
                    ),
                    diluted_disclosure_status=evidence_status_or_none(
                        raw.get("diluted_disclosure_status")
                    ),
                    basic_class_status=evidence_status_or_none(
                        raw.get("basic_class_status")
                    ),
                    diluted_class_status=evidence_status_or_none(
                        raw.get("diluted_class_status")
                    ),
                    basic_multiplier_status=evidence_status_or_none(
                        raw.get("basic_multiplier_status")
                    ),
                    diluted_multiplier_status=evidence_status_or_none(
                        raw.get("diluted_multiplier_status")
                    ),
                )
            )
    return Cpc41WindowProvenance(
        selected_periods=tuple(periods),
        basic_blocker=blocker(value.get("basic_blocker")),
        diluted_blocker=blocker(value.get("diluted_blocker")),
    )


def _share_class_mappings_to_json(
    mappings: tuple[ShareClassMapping, ...],
) -> list[dict[str, Any]]:
    return [
        {
            "class_id": mapping.class_id,
            "symbol": mapping.symbol,
            "kind": None if mapping.kind is None else mapping.kind.value,
            "per_share_class": (
                None
                if mapping.per_share_class is None
                else mapping.per_share_class.value
            ),
            "status": mapping.status.value,
            "economic_rights": mapping.economic_rights.value,
            "resolution_reason": (
                None
                if mapping.resolution_reason is None
                else mapping.resolution_reason.value
            ),
            "code_evidence": [
                {
                    "symbol": evidence.symbol,
                    "filed_years": list(evidence.filed_years),
                    "source": evidence.source,
                }
                for evidence in mapping.code_evidence
            ],
            "evidence": list(mapping.evidence),
        }
        for mapping in mappings
    ]


def _share_class_mappings_from_json(value: object) -> tuple[ShareClassMapping, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    result: list[ShareClassMapping] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            continue
        try:
            kind = None if raw.get("kind") is None else ShareKind(str(raw.get("kind")))
            per_share_class = (
                None
                if raw.get("per_share_class") is None
                else PerShareClass(str(raw.get("per_share_class")))
            )
            status = ShareClassMappingStatus(str(raw.get("status")))
            rights = EconomicRightsStatus(str(raw.get("economic_rights")))
            resolution_reason = (
                None
                if raw.get("resolution_reason") is None
                else ShareClassMappingReason(str(raw.get("resolution_reason")))
            )
        except (TypeError, ValueError):
            continue
        code_evidence: list[TickerCodeEvidence] = []
        raw_codes = raw.get("code_evidence", [])
        if isinstance(raw_codes, (list, tuple)):
            for code in raw_codes:
                if not isinstance(code, Mapping):
                    continue
                raw_years = code.get("filed_years", [])
                years = (
                    tuple(int(year) for year in raw_years)
                    if isinstance(raw_years, (list, tuple))
                    else ()
                )
                code_evidence.append(
                    TickerCodeEvidence(
                        symbol=str(code.get("symbol", "")),
                        filed_years=years,
                        source=str(code.get("source", "cvm_fca")),
                    )
                )
        raw_evidence = raw.get("evidence", [])
        result.append(
            ShareClassMapping(
                class_id=str(raw.get("class_id", "")),
                symbol=None if raw.get("symbol") is None else str(raw.get("symbol")),
                kind=kind,
                per_share_class=per_share_class,
                status=status,
                economic_rights=rights,
                resolution_reason=resolution_reason,
                code_evidence=tuple(code_evidence),
                evidence=(
                    tuple(str(item) for item in raw_evidence)
                    if isinstance(raw_evidence, (list, tuple))
                    else ()
                ),
            )
        )
    return tuple(result)


def _class_market_values_to_json(
    values: tuple[ClassMarketValue, ...],
) -> list[dict[str, Any]]:
    return [
        {
            "class_id": value.class_id,
            "symbol": value.symbol,
            "per_share_class": value.per_share_class.value,
            "price": None if value.price is None else str(value.price),
            "shares": None if value.shares is None else str(value.shares),
            "value": None if value.value is None else str(value.value),
            "price_basis": value.price_basis,
            "share_basis": value.share_basis,
            "null_reason": (
                None if value.null_reason is None else value.null_reason.value
            ),
        }
        for value in values
    ]


def _decimal(raw: object) -> Decimal | None:
    if raw is None:
        return None
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _outcome_to_row(outcome: AnalysisOutcome) -> AnalysisOutcomeRow:
    """Map a domain outcome to its dedicated PostgreSQL row."""
    return AnalysisOutcomeRow(
        run_id=outcome.run_id,
        ticker=outcome.ticker,
        status=outcome.status.value,
        no_analysis_reason=(
            None
            if outcome.no_analysis_reason is None
            else outcome.no_analysis_reason.value
        ),
        detail=outcome.detail,
        recorded_at=outcome.recorded_at,
    )


def _outcome_from_row(row: AnalysisOutcomeRow) -> AnalysisOutcome:
    """Map a dedicated PostgreSQL row back to a domain outcome."""
    return AnalysisOutcome(
        run_id=row.run_id,
        ticker=row.ticker,
        status=AnalysisStatus(row.status),
        recorded_at=row.recorded_at,
        no_analysis_reason=(
            None
            if row.no_analysis_reason is None
            else NoAnalysisReason(row.no_analysis_reason)
        ),
        detail=row.detail,
    )


def _class_market_values_from_json(value: object) -> tuple[ClassMarketValue, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    result: list[ClassMarketValue] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            continue
        try:
            per_share_class = PerShareClass(str(raw.get("per_share_class")))
            raw_reason = raw.get("null_reason")
            reason = None if raw_reason is None else NullReason(str(raw_reason))
        except (TypeError, ValueError):
            continue
        result.append(
            ClassMarketValue(
                class_id=str(raw.get("class_id", "")),
                symbol=str(raw.get("symbol", "")),
                per_share_class=per_share_class,
                price=_decimal(raw.get("price")),
                shares=_decimal(raw.get("shares")),
                value=_decimal(raw.get("value")),
                price_basis=str(raw.get("price_basis", "")),
                share_basis=str(raw.get("share_basis", "")),
                null_reason=reason,
            )
        )
    return tuple(result)


def _share_counts_to_json(counts: ShareCounts | None) -> dict[str, str | None] | None:
    if counts is None:
        return None
    return {
        "common": None if counts.common is None else str(counts.common),
        "preferred": None if counts.preferred is None else str(counts.preferred),
        "total": None if counts.total is None else str(counts.total),
        "preferred_a": None if counts.preferred_a is None else str(counts.preferred_a),
        "preferred_b": None if counts.preferred_b is None else str(counts.preferred_b),
        "preferred_other": (
            None if counts.preferred_other is None else str(counts.preferred_other)
        ),
    }


def _share_counts_from_json(value: object) -> ShareCounts | None:
    if not isinstance(value, Mapping):
        return None
    return ShareCounts(
        common=_decimal(value.get("common")),
        preferred=_decimal(value.get("preferred")),
        total=_decimal(value.get("total")),
        preferred_a=_decimal(value.get("preferred_a")),
        preferred_b=_decimal(value.get("preferred_b")),
        preferred_other=_decimal(value.get("preferred_other")),
    )


def _capital_composition_to_json(
    composition: CapitalComposition | None,
) -> dict[str, str | None] | None:
    if composition is None:
        return None
    return {
        "issued_total": (
            None if composition.issued_total is None else str(composition.issued_total)
        ),
        "treasury_common": (
            None
            if composition.treasury_common is None
            else str(composition.treasury_common)
        ),
        "treasury_preferred": (
            None
            if composition.treasury_preferred is None
            else str(composition.treasury_preferred)
        ),
        "treasury_total": (
            None
            if composition.treasury_total is None
            else str(composition.treasury_total)
        ),
    }


def _capital_composition_from_json(value: object) -> CapitalComposition | None:
    if not isinstance(value, Mapping):
        return None
    return CapitalComposition(
        issued_total=_decimal(value.get("issued_total")),
        treasury_common=_decimal(value.get("treasury_common")),
        treasury_preferred=_decimal(value.get("treasury_preferred")),
        treasury_total=_decimal(value.get("treasury_total")),
    )


def _capital_provenance_to_json(
    provenance: ShareCountProvenance | None,
) -> dict[str, Any] | None:
    if provenance is None:
        return None
    b3_reconciliation = provenance.b3_reconciliation
    return {
        "requested_year": provenance.requested_year,
        "filed_year": provenance.filed_year,
        "status": provenance.status,
        "source": provenance.source,
        "issued": _share_counts_to_json(provenance.issued),
        "outstanding": _share_counts_to_json(provenance.outstanding),
        "treasury": _capital_composition_to_json(provenance.treasury),
        "restatement_factor": (
            None
            if provenance.restatement_factor is None
            else str(provenance.restatement_factor)
        ),
        "actions": [
            {
                "approval_date": action.approval_date,
                "kind": action.kind,
                "common_before": (
                    None if action.common_before is None else str(action.common_before)
                ),
                "common_after": (
                    None if action.common_after is None else str(action.common_after)
                ),
                "preferred_before": (
                    None
                    if action.preferred_before is None
                    else str(action.preferred_before)
                ),
                "preferred_after": (
                    None
                    if action.preferred_after is None
                    else str(action.preferred_after)
                ),
                "total_before": (
                    None if action.total_before is None else str(action.total_before)
                ),
                "total_after": (
                    None if action.total_after is None else str(action.total_after)
                ),
            }
            for action in provenance.actions
        ],
        "evidence": list(provenance.evidence),
        "b3_reconciliation": _b3_reconciliation_to_json(b3_reconciliation),
    }


def _b3_reconciliation_to_json(
    reconciliation: B3CapitalEventReconciliation | None,
) -> dict[str, Any] | None:
    if reconciliation is None:
        return None
    return {
        "fetched": reconciliation.fetched,
        "accepted": reconciliation.accepted,
        "rejected": reconciliation.rejected,
        "deduplicated": reconciliation.deduplicated,
        "conflicting": reconciliation.conflicting,
        "rows": [
            {
                "status": row.status,
                "approval_date": row.approval_date,
                "kind": row.kind,
                "factor": row.factor,
                "last_date_prior": row.last_date_prior,
                "isin_code": row.isin_code,
                "asset_issued": row.asset_issued,
                "remarks": row.remarks,
            }
            for row in reconciliation.rows
        ],
    }


def _b3_reconciliation_from_json(
    value: object,
) -> B3CapitalEventReconciliation | None:
    if not isinstance(value, Mapping):
        return None

    def count(key: str) -> int:
        raw = value.get(key, 0)
        return raw if isinstance(raw, int) else 0

    raw_rows = value.get("rows", [])
    rows: list[B3CapitalEventEvidence] = []
    if isinstance(raw_rows, (list, tuple)):
        for raw_row in raw_rows:
            if not isinstance(raw_row, Mapping):
                continue
            rows.append(
                B3CapitalEventEvidence(
                    status=str(raw_row.get("status", "")),
                    approval_date=str(raw_row.get("approval_date", "")),
                    kind=str(raw_row.get("kind", "")),
                    factor=str(raw_row.get("factor", "")),
                    last_date_prior=str(raw_row.get("last_date_prior", "")),
                    isin_code=str(raw_row.get("isin_code", "")),
                    asset_issued=str(raw_row.get("asset_issued", "")),
                    remarks=str(raw_row.get("remarks", "")),
                )
            )
    return B3CapitalEventReconciliation(
        fetched=count("fetched"),
        accepted=count("accepted"),
        rejected=count("rejected"),
        deduplicated=count("deduplicated"),
        conflicting=count("conflicting"),
        rows=tuple(rows),
    )


def _capital_provenance_from_json(value: object) -> ShareCountProvenance | None:
    if not isinstance(value, Mapping):
        return None
    raw_evidence = value.get("evidence", [])
    raw_requested = value.get("requested_year", 0)
    raw_filed = value.get("filed_year")
    try:
        requested_year = int(str(raw_requested))
        filed_year = None if raw_filed is None else int(str(raw_filed))
    except (TypeError, ValueError):
        return None
    actions: list[CapitalActionEvidence] = []
    raw_actions = value.get("actions", [])
    if isinstance(raw_actions, (list, tuple)):
        for raw_action in raw_actions:
            if not isinstance(raw_action, Mapping):
                continue
            approval_date = raw_action.get("approval_date")
            kind = raw_action.get("kind")
            if not isinstance(approval_date, str) or not isinstance(kind, str):
                continue
            actions.append(
                CapitalActionEvidence(
                    approval_date=approval_date,
                    kind=kind,
                    common_before=_decimal(raw_action.get("common_before")),
                    common_after=_decimal(raw_action.get("common_after")),
                    preferred_before=_decimal(raw_action.get("preferred_before")),
                    preferred_after=_decimal(raw_action.get("preferred_after")),
                    total_before=_decimal(raw_action.get("total_before")),
                    total_after=_decimal(raw_action.get("total_after")),
                )
            )
    return ShareCountProvenance(
        requested_year=requested_year,
        filed_year=filed_year,
        status=str(value.get("status", "")),
        source=str(value.get("source", "cvm_fre")),
        issued=_share_counts_from_json(value.get("issued")),
        outstanding=_share_counts_from_json(value.get("outstanding")),
        treasury=_capital_composition_from_json(value.get("treasury")),
        restatement_factor=_decimal(value.get("restatement_factor")),
        actions=tuple(actions),
        evidence=(
            tuple(str(item) for item in raw_evidence)
            if isinstance(raw_evidence, (list, tuple))
            else ()
        ),
        b3_reconciliation=_b3_reconciliation_from_json(value.get("b3_reconciliation")),
    )


def _to_row(analysis: TickerAnalysis) -> TickerAnalysisRow:
    i = analysis.indicators
    return TickerAnalysisRow(
        ticker=analysis.ticker,
        view=analysis.view,
        setor=analysis.classification.setor,
        subsetor=analysis.classification.subsetor,
        segmento=analysis.classification.segmento,
        filed_regime=(
            analysis.filed_regime.value if analysis.filed_regime is not None else None
        ),
        regime_source=(
            analysis.regime_source.value if analysis.regime_source is not None else None
        ),
        issuer_name=analysis.issuer_name,
        issuer_cd_cvm=analysis.cd_cvm,
        issuer_cnpj=analysis.cnpj,
        debt_evidence_snapshot=(
            analysis.debt_evidence_snapshot.value
            if analysis.debt_evidence_snapshot is not None
            else None
        ),
        debt_evidence=_debt_evidence_to_json(analysis.debt_evidence),
        income_statement=_income_statement_to_json(analysis.income_statement),
        cash_flow_statement=_source_account_refs_to_json(analysis.cash_flow_statement),
        reference_date=analysis.reference_date,
        computed_at=analysis.computed_at,
        calculation_contract_version=analysis.calculation_contract_version,
        price=analysis.price,
        price_source_code=analysis.price_source_code,
        price_source_session=analysis.price_source_session,
        price_as_traded=analysis.price_as_traded,
        price_adjusted=analysis.price_adjusted,
        price_basis=analysis.price_basis,
        share_count_basis=analysis.share_count_basis,
        liquidity_basis=analysis.liquidity_basis,
        debt_basis=analysis.debt_basis,
        roic_tax_basis=analysis.roic_tax_basis,
        roe=i.roe,
        roe_total=i.roe_total,
        roa=i.roa,
        roa_total=i.roa_total,
        roic_statutory=i.roic_statutory,
        net_margin=i.net_margin,
        net_margin_total=i.net_margin_total,
        gross_margin=i.gross_margin,
        ebit_margin=i.ebit_margin,
        ebitda_margin=i.ebitda_margin,
        asset_turnover=i.asset_turnover,
        eps=i.eps,
        eps_basic=i.eps_basic,
        eps_diluted=i.eps_diluted,
        eps_basic_market=i.eps_basic_market,
        bvps=i.bvps,
        net_debt=i.net_debt,
        cash_equivalents=i.cash_equivalents,
        current_financial_investments=i.current_financial_investments,
        net_debt_to_ebitda=i.net_debt_to_ebitda,
        net_debt_to_ebit=i.net_debt_to_ebit,
        net_debt_to_equity=i.net_debt_to_equity,
        debt_to_equity=i.debt_to_equity,
        liabilities_to_assets=i.liabilities_to_assets,
        equity_to_assets=i.equity_to_assets,
        current_ratio=i.current_ratio,
        price_to_cfo=i.price_to_cfo,
        ev_cfo=i.ev_cfo,
        ev_fcf=i.ev_fcf,
        cash_ratio=i.cash_ratio,
        quick_ratio=i.quick_ratio,
        ev_revenue=i.ev_revenue,
        free_float=i.free_float,
        tag_along=i.tag_along,
        governance={
            "ipo_date": analysis.governance.ipo_date.isoformat()
            if analysis.governance.ipo_date
            else None,
            "listing_segment": analysis.governance.listing_segment,
            "listing_observed_on": analysis.governance.listing_observed_on.isoformat()
            if analysis.governance.listing_observed_on
            else None,
            "listing_source": analysis.governance.listing_source,
            "tag_along_source": analysis.governance.tag_along_source,
            "tag_along_reference": analysis.governance.tag_along_reference,
            "blocker": analysis.governance.blocker,
        },
        price_to_ebitda=i.price_to_ebitda,
        cfo_yield=i.cfo_yield,
        cfo_margin=i.cfo_margin,
        fcf_margin=i.fcf_margin,
        cash_conversion=i.cash_conversion,
        capex_to_cfo=i.capex_to_cfo,
        revenue_growth=i.revenue_growth,
        net_income_growth=i.net_income_growth,
        revenue_cagr_5y=i.revenue_cagr_5y,
        ebitda_cagr_5y=i.ebitda_cagr_5y,
        ebit_cagr_5y=i.ebit_cagr_5y,
        net_income_cagr_5y=i.net_income_cagr_5y,
        earnings_yield=i.earnings_yield,
        pe_basic=i.pe_basic,
        pe_diluted=i.pe_diluted,
        pb=i.pb,
        pe_basic_market=i.pe_basic_market,
        psr=i.psr,
        price_to_assets=i.price_to_assets,
        price_to_ebit=i.price_to_ebit,
        price_to_working_capital=i.price_to_working_capital,
        dividend_yield=i.dividend_yield,
        payout_cash_paid_in_period=i.payout_cash_paid_in_period,
        ev_ebitda=i.ev_ebitda,
        ev_ebit=i.ev_ebit,
        fcf=i.fcf,
        price_to_fcf=i.price_to_fcf,
        fcf_yield=i.fcf_yield,
        revenue=i.revenue,
        costs=i.costs,
        net_income=i.net_income,
        net_income_total=i.net_income_total,
        distributions_per_security=i.distributions_per_security,
        company_distributions_paid_in_period=(i.company_distributions_paid_in_period),
        total_assets=i.total_assets,
        total_liabilities=i.total_liabilities,
        current_assets=i.current_assets,
        noncurrent_assets=i.noncurrent_assets,
        current_liabilities=i.current_liabilities,
        noncurrent_liabilities=i.noncurrent_liabilities,
        equity=i.equity,
        equity_total=i.equity_total,
        market_cap=i.market_cap,
        enterprise_value=i.enterprise_value,
        non_controlling_interests=i.non_controlling_interests,
        shares=i.shares,
        null_reasons={k: v.value for k, v in i.null_reasons.items()},
        source_account_evidence=_source_account_evidence_to_json(
            i.source_account_evidence
        ),
        cpc41_window_provenance=_cpc41_window_provenance_to_json(
            i.cpc41_window_provenance
        ),
        share_class_mappings=_share_class_mappings_to_json(
            analysis.share_class_mappings
        ),
        class_market_values=_class_market_values_to_json(analysis.class_market_values),
        capital_provenance=_capital_provenance_to_json(analysis.capital_provenance),
    )


def _to_entity(row: TickerAnalysisRow) -> TickerAnalysis:
    return TickerAnalysis(
        ticker=row.ticker,
        classification=Classification(row.setor, row.subsetor, row.segmento),
        governance=_governance_from_row(row),
        reference_date=row.reference_date,
        computed_at=row.computed_at,
        calculation_contract_version=(
            row.calculation_contract_version or "legacy_unversioned"
        ),
        filed_regime=(
            AccountingRegime(row.filed_regime) if row.filed_regime is not None else None
        ),
        regime_source=(
            RegimeSource(row.regime_source) if row.regime_source is not None else None
        ),
        issuer_name=row.issuer_name,
        cd_cvm=row.issuer_cd_cvm,
        cnpj=row.issuer_cnpj,
        debt_evidence=_debt_evidence_from_json(row.debt_evidence),
        debt_evidence_snapshot=(
            DebtEvidenceSnapshot(row.debt_evidence_snapshot)
            if row.debt_evidence_snapshot is not None
            else None
        ),
        income_statement=_income_statement_from_json(row.income_statement),
        cash_flow_statement=_source_account_refs_from_json(row.cash_flow_statement),
        price=row.price,
        price_source_code=row.price_source_code,
        price_source_session=row.price_source_session,
        price_as_traded=row.price_as_traded,
        price_adjusted=row.price_adjusted,
        price_basis=row.price_basis,
        share_count_basis=row.share_count_basis,
        liquidity_basis=row.liquidity_basis,
        debt_basis=row.debt_basis,
        roic_tax_basis=row.roic_tax_basis,
        view=cast(AnalysisView, row.view),
        indicators=Indicators(
            roe=row.roe,
            roe_total=row.roe_total,
            roa=row.roa,
            roa_total=row.roa_total,
            roic_statutory=row.roic_statutory,
            net_margin=row.net_margin,
            net_margin_total=row.net_margin_total,
            gross_margin=row.gross_margin,
            ebit_margin=row.ebit_margin,
            ebitda_margin=row.ebitda_margin,
            asset_turnover=row.asset_turnover,
            eps=row.eps,
            eps_basic=row.eps_basic,
            eps_diluted=row.eps_diluted,
            eps_basic_market=row.eps_basic_market,
            bvps=row.bvps,
            net_debt=row.net_debt,
            cash_equivalents=row.cash_equivalents,
            current_financial_investments=row.current_financial_investments,
            net_debt_to_ebitda=row.net_debt_to_ebitda,
            net_debt_to_ebit=row.net_debt_to_ebit,
            net_debt_to_equity=row.net_debt_to_equity,
            debt_to_equity=row.debt_to_equity,
            liabilities_to_assets=row.liabilities_to_assets,
            equity_to_assets=row.equity_to_assets,
            current_ratio=row.current_ratio,
            price_to_cfo=row.price_to_cfo,
            ev_cfo=row.ev_cfo,
            ev_fcf=row.ev_fcf,
            cash_ratio=row.cash_ratio,
            quick_ratio=row.quick_ratio,
            ev_revenue=row.ev_revenue,
            free_float=row.free_float,
            tag_along=row.tag_along,
            price_to_ebitda=row.price_to_ebitda,
            cfo_yield=row.cfo_yield,
            cfo_margin=row.cfo_margin,
            fcf_margin=row.fcf_margin,
            cash_conversion=row.cash_conversion,
            capex_to_cfo=row.capex_to_cfo,
            revenue_growth=row.revenue_growth,
            net_income_growth=row.net_income_growth,
            revenue_cagr_5y=row.revenue_cagr_5y,
            ebitda_cagr_5y=row.ebitda_cagr_5y,
            ebit_cagr_5y=row.ebit_cagr_5y,
            net_income_cagr_5y=row.net_income_cagr_5y,
            earnings_yield=row.earnings_yield,
            pe_basic=row.pe_basic,
            pe_diluted=row.pe_diluted,
            pb=row.pb,
            pe_basic_market=row.pe_basic_market,
            psr=row.psr,
            price_to_assets=row.price_to_assets,
            price_to_ebit=row.price_to_ebit,
            price_to_working_capital=row.price_to_working_capital,
            dividend_yield=row.dividend_yield,
            payout_cash_paid_in_period=row.payout_cash_paid_in_period,
            ev_ebitda=row.ev_ebitda,
            ev_ebit=row.ev_ebit,
            fcf=row.fcf,
            price_to_fcf=row.price_to_fcf,
            fcf_yield=row.fcf_yield,
            revenue=row.revenue,
            costs=row.costs,
            net_income=row.net_income,
            net_income_total=row.net_income_total,
            distributions_per_security=row.distributions_per_security,
            company_distributions_paid_in_period=(
                row.company_distributions_paid_in_period
            ),
            total_assets=row.total_assets,
            total_liabilities=row.total_liabilities,
            current_assets=row.current_assets,
            noncurrent_assets=row.noncurrent_assets,
            current_liabilities=row.current_liabilities,
            noncurrent_liabilities=row.noncurrent_liabilities,
            equity=row.equity,
            equity_total=row.equity_total,
            market_cap=row.market_cap,
            enterprise_value=row.enterprise_value,
            non_controlling_interests=row.non_controlling_interests,
            shares=row.shares,
            source_account_evidence=_source_account_evidence_from_json(
                row.source_account_evidence
            ),
            cpc41_window_provenance=_cpc41_window_provenance_from_json(
                row.cpc41_window_provenance
            ),
            # Pre-vocabulary rows carry NULL: degrade to "unclassified" ({}).
            null_reasons={
                k: NullReason(v)
                for k, v in (row.null_reasons or {}).items()
                if k not in RETIRED_SECTOR_INDICATORS
            },
        ),
        share_class_mappings=_share_class_mappings_from_json(row.share_class_mappings),
        class_market_values=_class_market_values_from_json(row.class_market_values),
        capital_provenance=_capital_provenance_from_json(row.capital_provenance),
    )


class _RunKey(NamedTuple):
    """The identity and recency of one stored run, for prune selection."""

    id: int
    ticker: str
    view: str
    reference_date: date
    computed_at: datetime


def _latest_ids(runs: Iterable[_RunKey]) -> set[int]:
    """Keep one current TTM and one newest run per closed exercise.

    Mirrors the reads' latest-per-cell rule (newest ``computed_at``), with the row
    ``id`` as a deterministic tie-break so pruning is reproducible even in the
    (practically impossible — ``computed_at`` is one instant per run) case of a tie.
    """
    best: dict[tuple[str, str, date | None], tuple[datetime, int]] = {}
    for run in runs:
        cell = (
            run.ticker,
            run.view,
            run.reference_date if run.view == VIEW_CLOSED_YEAR else None,
        )
        candidate = (run.computed_at, run.id)
        if cell not in best or candidate > best[cell]:
            best[cell] = candidate
    return {row_id for _, row_id in best.values()}


def _legacy_row_condition() -> ColumnElement[bool]:
    """Return the SQL predicate for rows lacking current attribution evidence."""
    return or_(
        TickerAnalysisRow.null_reasons.is_(None),
        TickerAnalysisRow.regime_source.is_(None),
        and_(
            TickerAnalysisRow.filed_regime.is_(None),
            TickerAnalysisRow.regime_source != RegimeSource.SECTOR_FALLBACK.value,
        ),
        TickerAnalysisRow.debt_evidence_snapshot.is_(None),
        TickerAnalysisRow.source_account_evidence.is_(None),
        # CPC 41 window lineage exists only for TTM rows. A closed-year row
        # legitimately has no four-period window to persist.
        and_(
            TickerAnalysisRow.view == VIEW_TTM,
            TickerAnalysisRow.cpc41_window_provenance.is_(None),
        ),
        TickerAnalysisRow.share_class_mappings.is_(None),
        TickerAnalysisRow.class_market_values.is_(None),
    )


class SqlAlchemyAnalysisRepository:
    """Persists analyses and reads back the latest per ticker."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def save(self, analysis: TickerAnalysis) -> None:
        await self.save_many((analysis,))

    async def save_many(self, analyses: Sequence[TickerAnalysis]) -> None:
        """Write all views atomically, with bounded statements and stable lock order."""
        selected: dict[tuple[str, str, date], TickerAnalysis] = {}
        for analysis in analyses:
            key = (
                analysis.ticker,
                analysis.view,
                analysis.reference_date
                if analysis.view == VIEW_CLOSED_YEAR
                else date.min,
            )
            if key not in selected or selected[key].computed_at <= analysis.computed_at:
                selected[key] = analysis
        if not selected:
            return
        ordered = [selected[key] for key in sorted(selected)]
        async with self._session_factory() as session:
            # Point writes and overlapping multi-view batches must acquire their
            # ticker locks before any row (or the shared UI revision trigger).
            for ticker in sorted({analysis.ticker for analysis in ordered}):
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                    {"key": f"smaug.analysis:{ticker}"},
                )
            # Partial unique indexes require a separate statement per view.
            for view in (VIEW_TTM, VIEW_CLOSED_YEAR):
                rows = [_to_row(a) for a in ordered if a.view == view]
                for start in range(0, len(rows), 50):
                    values = [
                        {
                            column.name: getattr(row, column.name)
                            for column in TickerAnalysisRow.__table__.columns
                            if column.name != "id"
                        }
                        for row in rows[start : start + 50]
                    ]
                    statement = insert(TickerAnalysisRow).values(values)
                    await session.execute(self._upsert(statement, view))
            await session.commit()

    @staticmethod
    def _upsert(statement: Insert, view: AnalysisView) -> Insert:
        keys = ["ticker"]
        predicate = text("view = 'ttm_live'")
        if view == VIEW_CLOSED_YEAR:
            keys.append("reference_date")
            predicate = text("view = 'closed_year'")
        return statement.on_conflict_do_update(
            index_elements=keys,
            # A bound view parameter cannot prove a partial-index predicate
            # once PostgreSQL reuses a generic prepared plan.
            index_where=predicate,
            set_={
                column.name: statement.excluded[column.name]
                for column in TickerAnalysisRow.__table__.columns
                if column.name != "id"
            },
            # An older concurrent calculation must not overwrite a newer one.
            where=TickerAnalysisRow.computed_at <= statement.excluded.computed_at,
        )

    async def save_outcome(self, outcome: AnalysisOutcome) -> None:
        """Persist one ticker/run outcome without creating a ticker-analysis row."""
        async with self._session_factory() as session:
            session.add(_outcome_to_row(outcome))
            await session.commit()

    async def latest_outcomes(
        self, tickers: Sequence[str]
    ) -> dict[str, AnalysisOutcome]:
        """Read the newest outcome for each requested ticker."""
        requested = tuple(dict.fromkeys(tickers))
        if not requested:
            return {}
        ranked = (
            select(
                AnalysisOutcomeRow.id,
                func.row_number()
                .over(
                    partition_by=AnalysisOutcomeRow.ticker,
                    order_by=(
                        AnalysisOutcomeRow.recorded_at.desc(),
                        AnalysisOutcomeRow.id.desc(),
                    ),
                )
                .label("row_number"),
            )
            .where(AnalysisOutcomeRow.ticker.in_(requested))
            .subquery()
        )
        stmt = (
            select(AnalysisOutcomeRow)
            .join(ranked, AnalysisOutcomeRow.id == ranked.c.id)
            .where(ranked.c.row_number == 1)
            .order_by(
                AnalysisOutcomeRow.recorded_at.desc(),
                AnalysisOutcomeRow.id.desc(),
            )
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return {row.ticker: _outcome_from_row(row) for row in rows}

    async def latest(self, ticker: str) -> TickerAnalysis | None:
        stmt = (
            select(TickerAnalysisRow)
            .where(
                TickerAnalysisRow.ticker == ticker,
                TickerAnalysisRow.view == VIEW_TTM,
            )
            .order_by(TickerAnalysisRow.computed_at.desc(), TickerAnalysisRow.id.desc())
            .limit(1)
        )
        async with self._session_factory() as session:
            row = (await session.execute(stmt)).scalars().first()
        return _to_entity(row) if row is not None else None

    async def all_latest(self) -> list[TickerAnalysis]:
        stmt = (
            select(TickerAnalysisRow)
            .where(TickerAnalysisRow.view == VIEW_TTM)
            .order_by(TickerAnalysisRow.computed_at.desc(), TickerAnalysisRow.id.desc())
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [_to_entity(row) for row in rows]

    async def outdated_tickers(self) -> frozenset[str]:
        """Find tickers whose current analysis used another calculation contract."""
        current = (
            select(
                TickerAnalysisRow.ticker,
                TickerAnalysisRow.calculation_contract_version.label("version"),
            )
            .distinct(TickerAnalysisRow.ticker)
            .where(TickerAnalysisRow.view.in_((VIEW_TTM, VIEW_CLOSED_YEAR)))
            .order_by(
                TickerAnalysisRow.ticker,
                (TickerAnalysisRow.view == VIEW_TTM).desc(),
                TickerAnalysisRow.reference_date.desc(),
            )
            .subquery()
        )
        stmt = select(current.c.ticker).where(
            current.c.version != CALCULATION_CONTRACT_VERSION
        )
        async with self._session_factory() as session:
            return frozenset(await session.scalars(stmt))

    async def has_analysis(self) -> bool:
        query = select(TickerAnalysisRow.id).where(
            TickerAnalysisRow.view.in_((VIEW_TTM, VIEW_CLOSED_YEAR))
        )
        async with self._session_factory() as session:
            return bool(await session.scalar(select(query.exists())))

    async def section_analyses(
        self, tickers: Sequence[str] | None
    ) -> list[TickerAnalysis]:
        """Select the live analysis, falling back to the latest closed year."""
        stmt = (
            select(TickerAnalysisRow)
            .distinct(TickerAnalysisRow.ticker)
            .where(TickerAnalysisRow.view.in_((VIEW_TTM, VIEW_CLOSED_YEAR)))
            .order_by(
                TickerAnalysisRow.ticker,
                (TickerAnalysisRow.view == VIEW_TTM).desc(),
                TickerAnalysisRow.reference_date.desc(),
                TickerAnalysisRow.computed_at.desc(),
                TickerAnalysisRow.id.desc(),
            )
        )
        if tickers is not None:
            stmt = stmt.where(TickerAnalysisRow.ticker.in_(tickers))
        async with self._session_factory() as session:
            rows = (await session.scalars(stmt)).all()
        return [_to_entity(row) for row in rows]

    async def history(self, ticker: str) -> list[TickerAnalysis]:
        """Latest computation per closed fiscal year, oldest → newest."""
        stmt = (
            select(TickerAnalysisRow)
            .where(
                TickerAnalysisRow.ticker == ticker,
                TickerAnalysisRow.view == VIEW_CLOSED_YEAR,
            )
            .order_by(TickerAnalysisRow.reference_date)
        )
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [_to_entity(row) for row in rows]

    async def storage_scope(self, tickers: Sequence[str]) -> AnalysisStorageScope:
        """Count current, stale, and legacy rows for a doctor request.

        The normal reads intentionally collapse superseded computations.  This
        diagnostic projection reads all rows for the requested tickers and uses
        the same ``(ticker, view, reference_date, computed_at)`` rule as
        ``prune`` to identify stale rows.  A row is legacy when it predates any
        of the persisted attribution contracts that doctor relies on; nullable
        business inputs such as ``capital_provenance`` are not part of this
        check because they can legitimately be absent for a current filing.
        """
        requested = tuple(dict.fromkeys(tickers))
        if not requested:
            return AnalysisStorageScope(0, 0, 0)
        # This is deliberately an aggregate projection. Doctor needs neither
        # indicator numerics nor JSON payloads to count rows, stale history, or
        # legacy provenance; selecting ORM entities here made a whole exchange
        # report unnecessarily deserialize every persisted column.
        legacy = _legacy_row_condition()
        rank = func.row_number().over(
            partition_by=(
                TickerAnalysisRow.ticker,
                TickerAnalysisRow.view,
                case(
                    (
                        TickerAnalysisRow.view == VIEW_CLOSED_YEAR,
                        TickerAnalysisRow.reference_date,
                    ),
                    else_=None,
                ),
            ),
            order_by=(
                TickerAnalysisRow.computed_at.desc(),
                TickerAnalysisRow.id.desc(),
            ),
        )
        ranked = (
            select(
                TickerAnalysisRow.id,
                rank.label("rank"),
                case((legacy, 1), else_=0).label("legacy"),
            )
            .where(TickerAnalysisRow.ticker.in_(requested))
            .subquery()
        )
        stmt = select(
            func.count(ranked.c.id),
            func.coalesce(func.sum(case((ranked.c.rank > 1, 1), else_=0)), 0),
            func.coalesce(func.sum(ranked.c.legacy), 0),
        )
        async with self._session_factory() as session:
            stored, stale, legacy_rows = (await session.execute(stmt)).one()
        return AnalysisStorageScope(
            persisted_rows=int(stored),
            stale_rows=int(stale),
            legacy_rows=int(legacy_rows),
        )

    async def prune(self) -> PruneResult:
        """Delete every superseded run, keeping only the latest per cell (#71).

        Normal writes already replace recalculations. This compatibility command
        reads only identity columns and can clean a database before migration.
        """
        keys = select(
            TickerAnalysisRow.id,
            TickerAnalysisRow.ticker,
            TickerAnalysisRow.view,
            TickerAnalysisRow.reference_date,
            TickerAnalysisRow.computed_at,
        )
        async with self._session_factory() as session:
            runs = [_RunKey(*row) for row in (await session.execute(keys)).all()]
            keep = _latest_ids(runs)
            if keep:
                await session.execute(
                    delete(TickerAnalysisRow).where(TickerAnalysisRow.id.not_in(keep))
                )
                await session.commit()
        # Every row is either kept or deleted, so this is exact — no need to read a
        # driver-specific rowcount back.
        return PruneResult(deleted=len(runs) - len(keep), kept=len(keep))


def _governance_from_row(row: TickerAnalysisRow) -> Governance:
    data = row.governance or {}
    ipo_date = data.get("ipo_date")
    observed = data.get("listing_observed_on")
    return Governance(
        ipo_date=date.fromisoformat(ipo_date) if ipo_date else None,
        listing_segment=data.get("listing_segment"),
        listing_observed_on=date.fromisoformat(observed) if observed else None,
        listing_source=data.get("listing_source"),
        tag_along=row.tag_along,
        tag_along_source=data.get("tag_along_source"),
        tag_along_reference=data.get("tag_along_reference"),
        blocker=data.get("blocker", "missing_tag_along_evidence"),
    )
