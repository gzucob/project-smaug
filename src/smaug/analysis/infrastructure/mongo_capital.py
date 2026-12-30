"""Reads the capital raw mirror (Mongo) into per-year **outstanding** share counts.

Two filings, read together, because neither says it all:

* ``CAPITAL`` — the FRE, which files the shares **issued**, split by class.
  The primary count.
* ``CAPITAL_DFP`` — the statements' own ``composicao_capital``, the only filing
  that names the shares held **in treasury**. Those are issued but not
  outstanding, and the counts served here are net of them.

The analysis needs a count for each view: the fiscal year of a closed-year
analysis, and the current year for the live TTM. A year that was never ingested
falls back to the nearest *earlier* year on file — share counts move slowly, and
an adjacent year beats no indicator at all. A year with nothing before it yields
``None``.

Two readings of the same filing, for two different jobs:

* ``counts`` — the classes, which the market cap sums price by price.
  Served for every ticker, units included: the cap needs the underlying classes
  precisely because a unit's quote prices a bundle.
* ``outstanding`` — the closing total used by VPA and persisted as scale context.
  CPC 41 LPA uses the issuer's weighted denominator instead. A unit divides the
  underlying closing total by its FCA bundle count;
  when the FCA identifies a unit but its composition is unreadable, the result
  is null rather than silently reverting to the underlying-share denominator.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from smaug.analysis.domain.capital import (
    BaseChange,
    CorporateAction,
    ExchangeAction,
    RestatementStep,
    filed_scale,
    outstanding_counts,
    proven_outstanding_counts,
    restatement_factors,
    restatement_timeline,
    same_base_scale,
    statement_matches,
    statement_share_scale,
)
from smaug.analysis.domain.financials import (
    B3CapitalEventEvidence,
    B3CapitalEventReconciliation,
    CapitalActionEvidence,
    CapitalComposition,
    ShareCountProvenance,
    ShareCounts,
)
from smaug.analysis.domain.indicators import NullReason
from smaug.analysis.domain.ports import BaseChangeReader
from smaug.analysis.infrastructure.mirror import mirror_filter, no_registrant
from smaug.analysis.infrastructure.read_cache import AsyncReadCache
from smaug.portfolio.domain.company import RegistrantResolver, UnitResolver, no_units
from smaug.shared.logging import get_logger

logger = get_logger(__name__)

CAPITAL_MODULE = "CAPITAL"
TREASURY_MODULE = "CAPITAL_DFP"
CAPITAL_EVENT_MODULE = "CAPITAL_EVENT"
CAPITAL_EVENT_B3_MODULE = "CAPITAL_EVENT_B3"

_PAID_IN_CAPITAL = "Capital Integralizado"
# What stands in when a filing carries no paid-in row, in order of preference.
_FALLBACK_CAPITAL = ("Capital Emitido", "Capital Subscrito")


class RawCollection(Protocol):
    """Minimal read surface over the ``raw_ingestions`` collection."""

    def find(self, filter: Mapping[str, Any], /) -> Any: ...


class ValidationCollection(Protocol):
    """Validation lookup used to fail closed on a rejected B3 batch."""

    async def find_one(
        self,
        filter: Mapping[str, object],
        *,
        sort: list[tuple[str, int]],
    ) -> Mapping[str, object] | None: ...


@dataclass(frozen=True, slots=True)
class _ExchangeEventRow:
    """One valid B3 stock-event row before economic grouping."""

    source_identity: str
    approval_date: str
    approval_date_raw: str
    kind: str
    factor: Decimal
    factor_raw: str
    last_date_prior: date
    last_date_prior_raw: str
    isin_code: str
    asset_issued: str
    remarks: str


@dataclass(frozen=True, slots=True)
class _ExchangeEventReading:
    """The safe restatement actions and their row-level provenance."""

    actions: tuple[ExchangeAction, ...]
    reconciliation: B3CapitalEventReconciliation


def _dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        parsed = Decimal(str(value))
        return parsed if parsed.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _positive(value: Any) -> Decimal | None:
    """A share count that can serve as a denominator, else ``None``.

    The FRE writes a class the company does not have as ``0`` (every single-class
    filer writes zero preferred shares), and zero shares is never a fact to divide
    by — it is an absence. Naming it ``None`` here keeps it out of the cap.
    """
    count = _dec(value)
    return count if count is not None and count > 0 else None


def _upper(value: Any) -> str:
    return str(value).strip().upper() if value is not None else ""


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _br_decimal(value: Any) -> Decimal | None:
    """A number as B3 writes it: ``7.900,00000000000`` is seven thousand nine hundred.

    The thousands separator is the period and the decimal is the comma.
    """
    if value is None:
        return None
    text = str(value).strip().replace(".", "").replace(",", ".")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _br_date(value: Any) -> date | None:
    """A date as B3 writes it: ``15/04/2024``."""
    if not isinstance(value, str):
        return None
    parts = value.strip().split("/")
    if len(parts) != 3:
        return None
    try:
        return date(int(parts[2]), int(parts[1]), int(parts[0]))
    except ValueError:
        return None


# What B3's ``factor`` means, which is not the same thing for all three actions.
# A DESDOBRAMENTO or BONIFICACAO files the **percentage of new shares** — BBAS3's
# 1:2 split is 100, SAPR4's 1:3 is 200, a 10% bonus is 10 — while a GRUPAMENTO
# files the multiplier outright: HAPV3's 1:15 is 0.0667, MGLU3's 1:10 is 0.10.
# Reading one as the other turns a 10% bonus into a tenfold one.
_EXCHANGE_RATIO: dict[str, Callable[[Decimal], Decimal]] = {
    "DESDOBRAMENTO": lambda factor: 1 + factor / 100,
    "BONIFICACAO": lambda factor: 1 + factor / 100,
    "GRUPAMENTO": lambda factor: factor,
}


def _sum(*counts: Decimal | None) -> Decimal | None:
    """The class counts added up — the stand-in when the filer's total is unusable.

    BBAS3's 2023 FRE files its 5.73 bn ordinary shares and then writes ``0`` in the
    total column (#39). Dropping the whole filing over that one blank column sent
    the year back to 2022's 2.87 bn — pricing the company at half its size, right
    across the 2:1 bonus. The classes are the filing's own numbers, so adding them
    is a reading of what was filed, not a repair of it.
    """
    present = [count for count in counts if count is not None]
    return sum(present, Decimal(0)) if present else None


def _preferred_subclass_counts(
    payload: Mapping[str, Any], aggregate: Decimal | None
) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """PNA, PNB and every other named preferred class from FRE's class ledger."""
    raw = payload.get("share_class_counts")
    if (
        aggregate is None
        or not isinstance(raw, Sequence)
        or isinstance(raw, (str, bytes))
    ):
        return None, None, None
    counts: dict[str, Decimal] = {}
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        label = _upper(item.get("share_class"))
        if not label.startswith("PREFERENCIAL CLASSE "):
            continue
        count = _positive(item.get("shares"))
        if count is None or label in counts:
            return None, None, None
        counts[label] = count
    if not counts or sum(counts.values(), Decimal(0)) > aggregate:
        return None, None, None
    preferred_a = counts.pop("PREFERENCIAL CLASSE A", None)
    preferred_b = counts.pop("PREFERENCIAL CLASSE B", None)
    if (
        preferred_a is None
        and preferred_b is None
        and list(counts.values()) == [aggregate]
    ):
        # One class outside A/B holding every preferred share is the company's PN
        # under another name (Schulz files SHUL4 as "Classe U").
        return None, None, None
    preferred_other = sum(counts.values(), Decimal(0)) or None
    return preferred_a, preferred_b, preferred_other


def _rank(payload: Mapping[str, Any]) -> tuple[int, str]:
    """How one filed capital row beats another: newest amendment, newest approval.

    The approval date is an ISO ``YYYY-MM-DD`` string, so it sorts as filed; a row
    that carries none (any document mirrored before #86) ranks below every dated
    one rather than competing on ingestion order.
    """
    version = payload.get("version")
    approval = payload.get("approval_date")
    return (
        version if isinstance(version, int) else 0,
        approval if isinstance(approval, str) else "",
    )


def _year_of(reference_date: Any) -> int | None:
    """Year from an ISO ``YYYY-MM-DD`` reference date, or None if unparseable."""
    if not isinstance(reference_date, str) or len(reference_date) < 4:
        return None
    try:
        return int(reference_date[:4])
    except ValueError:
        return None


def _served_year[Filed](
    by_year: dict[int, Filed], ticker: str, year: int, what: str
) -> int | None:
    """The filed year that stands for ``year``, or the nearest earlier one on file.

    Say so when it is not the year asked for: a year priced on an adjacent year's
    shares is an approximation, and a silent approximation is indistinguishable from
    a fact (#39). VALE3 has no 2023/2024 FRE in the mirror.
    """
    candidates = [filed for filed in by_year if filed <= year]
    if not candidates:
        return None
    served = max(candidates)
    if served != year:
        logger.info(
            "No %d %s filing for %s; using the %d one", year, what, ticker, served
        )
    return served


def _scaled(counts: ShareCounts, factor: Decimal) -> ShareCounts:
    """``counts`` restated onto the current share base."""
    if factor == 1:
        return counts

    def apply(count: Decimal | None) -> Decimal | None:
        return None if count is None else count * factor

    return ShareCounts(
        common=apply(counts.common),
        preferred=apply(counts.preferred),
        total=apply(counts.total),
        preferred_a=apply(counts.preferred_a),
        preferred_b=apply(counts.preferred_b),
        preferred_other=apply(counts.preferred_other),
    )


def _no_unit_composition(_ticker: str) -> int | None:
    """The default resolver: no ticker is a unit, so the filed total stands."""
    return None


@dataclass(frozen=True, slots=True)
class _StatementCapital:
    """One selected statement, with an independently resolved share scale."""

    reference_date: date
    version: int
    issued: ShareCounts | None
    composition: CapitalComposition | None
    scale: Decimal | None
    status: str
    anchors: tuple[str, ...] = ()
    payload: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class _FiledCapital:
    """The capital selected for one FRE year and the filing it was read from."""

    counts: ShareCounts
    source: str = "cvm_fre"
    evidence: tuple[str, ...] = ("cvm_fre.issued",)


def _fre_counts(payload: Mapping[str, Any]) -> ShareCounts | None:
    """The class counts of one FRE capital row, or ``None`` when it counts none."""
    common = _positive(payload.get("common_shares"))
    preferred = _positive(payload.get("preferred_shares"))
    total = _positive(payload.get("total_shares")) or _sum(common, preferred)
    if total is None:
        return None
    preferred_a, preferred_b, preferred_other = _preferred_subclass_counts(
        payload, preferred
    )
    return ShareCounts(
        common=common,
        preferred=preferred,
        total=total,
        preferred_a=preferred_a,
        preferred_b=preferred_b,
        preferred_other=preferred_other,
    )


def _fallback_capital(
    rows: Sequence[Mapping[str, Any]], statement: _StatementCapital | None
) -> _FiledCapital | None:
    """The capital of a filing without a paid-in row, vouched for by the statement.

    Issued and subscribed capital may count shares that were never paid in, so a row
    stands only when the year's own statement files the same total. When the two
    were filed on different dates and a buyback separates them, the statement's
    count is the one served: its treasury balance is of the same date.
    """
    if statement is None or statement.payload is None:
        return None
    filed_total = _positive(statement.payload.get("total_shares"))
    candidates = [
        (kind, counts)
        for kind in _FALLBACK_CAPITAL
        for row in sorted(rows, key=_rank, reverse=True)
        if row.get("capital_type") == kind and (counts := _fre_counts(row)) is not None
    ]
    for kind, counts in candidates:
        assert counts.total is not None
        if statement_matches(counts.total, filed_total):
            return _FiledCapital(
                counts, evidence=("cvm_fre.issued", f"cvm_fre.capital_type={kind}")
            )
    for kind, counts in candidates:
        assert counts.total is not None
        scale = same_base_scale(counts.total, filed_total)
        issued = _statement_issued(statement.payload, scale)
        if issued is not None:
            return _FiledCapital(
                issued,
                source="cvm_dfp",
                evidence=(
                    "cvm_dfp.issued",
                    f"reference_date={statement.reference_date.isoformat()}",
                    f"version={statement.version}",
                    f"share_scale={scale}",
                    f"cvm_fre.scale_witness={kind}:{counts.total}",
                ),
            )
    return None


def _statement_composition(payload: Mapping[str, Any]) -> CapitalComposition:
    return CapitalComposition(
        issued_total=_positive(payload.get("total_shares")),
        treasury_common=_dec(payload.get("treasury_common_shares")),
        treasury_preferred=_dec(payload.get("treasury_preferred_shares")),
        treasury_total=_dec(payload.get("treasury_total_shares")),
    )


def _statement_issued(
    payload: Mapping[str, Any], scale: Decimal | None
) -> ShareCounts | None:
    values = tuple(
        _dec(payload.get(field))
        for field in ("common_shares", "preferred_shares", "total_shares")
    )
    if scale is None or any(value is None or value < 0 for value in values):
        return None
    common, preferred, total = values
    assert common is not None
    assert preferred is not None
    assert total is not None
    if total <= 0 or common + preferred != total:
        return None
    if any(value != value.to_integral_value() for value in values if value is not None):
        return None
    return ShareCounts(
        common=common * scale if common > 0 else None,
        preferred=preferred * scale if preferred > 0 else None,
        total=total * scale,
    )


type _RestatementInputs = tuple[
    dict[int, Decimal],
    list[Decimal],
    tuple[CorporateAction, ...],
    tuple[BaseChange, ...],
    tuple[ExchangeAction, ...],
]


class MongoSharesReader:
    """Serves the outstanding share counts per fiscal year from the raw mirror."""

    def __init__(
        self,
        collection: RawCollection,
        *,
        registrant_resolver: RegistrantResolver = no_registrant,
        base_changes: BaseChangeReader | None = None,
        validation_collection: ValidationCollection | None = None,
        unit_composition_resolver: Callable[[str], int | None] = _no_unit_composition,
        unit_resolver: UnitResolver = no_units,
    ) -> None:
        self._collection = collection
        self._registrant = registrant_resolver
        # Only wired where the price arrives as traded: it dates the chain off
        # the very series that will be divided by it. ``None`` leaves
        # the timeline on the filed counts alone.
        self._base_changes = base_changes
        self._validations = validation_collection
        # The FCA-derived bundle ratio (``CompanyIdentity.shares_per_unit``,
        # #212) — curated for no ticker, injected by the CLI like every other
        # registry-backed resolver.
        self._unit_composition = unit_composition_resolver
        self._is_unit = unit_resolver
        self._statement_cache = AsyncReadCache[str, dict[int, _StatementCapital]]()
        self._fre_cache = AsyncReadCache[str, dict[int, _FiledCapital]]()
        self._composition_cache = AsyncReadCache[str, dict[int, CapitalComposition]]()
        self._action_cache = AsyncReadCache[str, tuple[CorporateAction, ...]]()
        self._exchange_cache = AsyncReadCache[str, _ExchangeEventReading]()
        self._restatement_cache = AsyncReadCache[str, _RestatementInputs]()
        self._factor_cache = AsyncReadCache[str, dict[int, Decimal]]()

    async def outstanding(self, ticker: str, year: int) -> Decimal | None:
        filed = await self.counts(ticker, year)
        if filed is None or filed.total is None:
            return None
        per_unit = self._unit_composition(ticker)
        if per_unit is not None:
            # A unit bundles ``per_unit`` underlying shares (1 ON + 2 PN), so the
            # per-*unit* VPA divides by the number of units, aligning book value
            # with the unit's own quoted price (#38). CPC 41 LPA is filed by
            # economic class and composed separately.
            return filed.total / per_unit
        if self._is_unit(ticker):
            logger.warning(
                "No readable FCA unit composition for %s; per-unit shares are null",
                ticker,
            )
            return None
        return filed.total

    async def strict_counts(self, ticker: str, year: int) -> ShareCounts | None:
        """Return only counts proven to be outstanding, never issued fallback."""
        by_year = await self._by_year(ticker)
        served = _served_year(by_year, ticker, year, "capital")
        if served is None:
            return None
        issued = by_year[served]
        net = proven_outstanding_counts(issued, await self._composition(ticker, year))
        if net is None:
            logger.info(
                "No reconciled treasury composition for %s %d; strict counts null",
                ticker,
                year,
            )
            return None
        return _scaled(net, await self._factor(ticker, by_year, served))

    async def strict_outstanding(self, ticker: str, year: int) -> Decimal | None:
        """Return the strict total, applying a unit denominator when applicable."""
        filed = await self.strict_counts(ticker, year)
        if filed is None or filed.total is None:
            return None
        per_unit = self._unit_composition(ticker)
        if per_unit is not None:
            return filed.total / per_unit
        if self._is_unit(ticker):
            return None
        return filed.total

    def counts_null_reason(self, ticker: str, year: int) -> NullReason | None:
        """Name why strict class counts cannot establish outstanding shares."""
        # A synchronous reason is deliberately conservative: the raw mirror is
        # asynchronous, so the presence of a filing is proven by the async
        # provenance method. This method still names the structural unit blocker
        # immediately; the use case adds the async provenance status when present.
        if self._is_unit(ticker) and self._unit_composition(ticker) is None:
            return NullReason.MISSING_UNIT_COMPOSITION
        return None

    async def capital_provenance(
        self, ticker: str, year: int
    ) -> ShareCountProvenance | None:
        """Expose the CVM issued/treasury/restatement evidence for one reading."""
        by_year = await self._by_year(ticker)
        served = _served_year(by_year, ticker, year, "capital")
        if served is None:
            return ShareCountProvenance(
                requested_year=year,
                filed_year=None,
                status="missing_filing",
                evidence=("cvm_fre.capital_absent",),
            )
        issued = by_year[served]
        statement = None
        filed = (await self._filed_capital(ticker)).get(served)
        if filed is None:
            statement = (await self._statement_capital(ticker)).get(served)
        source = "cvm_dfp" if filed is None else filed.source
        source_evidence = (
            (filed.evidence if filed is not None else ("cvm_fre.issued",))
            if statement is None
            else (
                "cvm_dfp.issued",
                f"reference_date={statement.reference_date.isoformat()}",
                f"version={statement.version}",
                f"share_scale={statement.scale}",
                *statement.anchors,
            )
        )
        if statement is not None and statement.issued is None:
            return ShareCountProvenance(
                requested_year=year,
                filed_year=served,
                source=source,
                status=statement.status,
                treasury=statement.composition,
                evidence=source_evidence,
            )
        treasury = await self._composition(ticker, year)
        net = (
            outstanding_counts(issued, treasury)
            if statement is None
            else proven_outstanding_counts(issued, treasury)
        )
        b3_reading = await self._exchange_event_reading(ticker)
        declared_actions = await self._declared_actions(ticker)
        factor = await self._factor(ticker, by_year, served)
        if net is None:
            return ShareCountProvenance(
                requested_year=year,
                filed_year=served,
                status="missing_treasury_composition",
                source=source,
                issued=issued,
                treasury=treasury,
                restatement_factor=factor,
                actions=tuple(
                    _capital_action_evidence(action) for action in declared_actions
                ),
                evidence=(*source_evidence, "cvm_dfp.treasury_unreconciled"),
                b3_reconciliation=b3_reading.reconciliation,
            )
        outstanding = _scaled(net, factor)
        evidence = [*source_evidence, "cvm_dfp.treasury"]
        if served != year:
            evidence.append("nearest_prior_filing")
        if factor != 1:
            evidence.append("cvm_b3.restatement_factor")
        if b3_reading.reconciliation.conflicting:
            evidence.append("b3.capital_event.conflict")
        return ShareCountProvenance(
            requested_year=year,
            filed_year=served,
            status="resolved",
            source=source,
            issued=issued,
            outstanding=outstanding,
            treasury=treasury,
            restatement_factor=factor,
            actions=tuple(
                _capital_action_evidence(action) for action in declared_actions
            ),
            evidence=tuple(evidence),
            b3_reconciliation=b3_reading.reconciliation,
        )

    def outstanding_null_reason(self, ticker: str, year: int) -> NullReason | None:
        """Name an unreadable unit denominator separately from a missing filing."""
        if self._is_unit(ticker) and self._unit_composition(ticker) is None:
            return NullReason.MISSING_UNIT_COMPOSITION
        return None

    async def counts(self, ticker: str, year: int) -> ShareCounts | None:
        """The issued classes net of treasury, restated onto the current base.

        When the treasury composition cannot be read — no filing for the year, or a
        scale that will not reconcile against the FRE — the issued count
        is served as it stands and the approximation is logged. It over-counts by
        the buyback (a few percent), where a treasury figure subtracted at a guessed
        scale could be off by a thousand.

        The counts served for a year that predates a split/bonus/grupamento are
        multiplied onto the **current** share base: the per-share series
        stays continuous, and the count pairs with the price it multiplies — the
        exchange's as-traded close is divided by exactly the same moves,
        and a mismatch is worth the whole action: an as-filed pre-bonus count
        against an adjusted price undercounted BBAS3's pre-2023 caps by the bonus.
        The as-filed reading stays derivable: the mirror keeps every filing, and the
        factor is recomputed from it on every read, never stored.
        """
        # Preserve the FRE method, including its documented issued fallback.
        # A new statement root is admitted only with its own complete proof.
        if not await self._fre_by_year(ticker):
            return await self.strict_counts(ticker, year)
        by_year = await self._by_year(ticker)
        served = _served_year(by_year, ticker, year, "capital")
        if served is None:
            return None
        issued = by_year[served]
        net = outstanding_counts(issued, await self._composition(ticker, year))
        if net is None:
            logger.info(
                "No readable treasury composition for %s %d; "
                "serving the issued count, which includes any treasury shares",
                ticker,
                year,
            )
            net = issued
        factor = await self._factor(ticker, by_year, served)
        if factor != 1:
            logger.info(
                "Restating %s %d share counts onto the current base (x%s)",
                ticker,
                served,
                factor,
            )
        return _scaled(net, factor)

    async def _exchange_actions(self, ticker: str) -> tuple[ExchangeAction, ...]:
        """Return safe whole-base actions after reconciling B3's raw rows."""
        return (await self._exchange_event_reading(ticker)).actions

    async def _exchange_event_reading(self, ticker: str) -> _ExchangeEventReading:
        return await self._exchange_cache.get(
            ticker, lambda: self._read_exchange_event_reading(ticker)
        )

    async def _read_exchange_event_reading(self, ticker: str) -> _ExchangeEventReading:
        """Read B3 rows without letting an amendment or duplicate change the chain."""
        validation = await self._latest_capital_validation(ticker)
        cursor = self._collection.find(
            mirror_filter(
                ticker,
                self._registrant,
                source="b3",
                module=CAPITAL_EVENT_B3_MODULE,
            )
        ).sort("fetched_at", 1)

        fetched = 0
        rejected = 0
        exact_duplicates = 0
        rows: list[_ExchangeEventRow] = []
        evidence: list[B3CapitalEventEvidence] = []
        seen_source: set[str] = set()
        async for document in cursor:
            fetched += 1
            payload = document.get("payload")
            if not isinstance(payload, Mapping):
                rejected += 1
                continue
            parsed = _exchange_event_row(payload)
            if parsed is None:
                rejected += 1
                evidence.append(_b3_event_evidence(payload, status="rejected"))
                continue
            if parsed.source_identity in seen_source:
                exact_duplicates += 1
                evidence.append(_b3_event_evidence(payload, status="deduplicated"))
                continue
            seen_source.add(parsed.source_identity)
            rows.append(parsed)

        groups: dict[tuple[str, str, str], list[_ExchangeEventRow]] = {}
        for row in rows:
            groups.setdefault(
                (row.approval_date, row.kind, str(row.factor.normalize())), []
            ).append(row)

        actions: list[ExchangeAction] = []
        conflicting = 0
        for (approval, kind, _factor), members in sorted(groups.items()):
            amendments = {
                (member.last_date_prior.isoformat(), member.remarks)
                for member in members
            }
            if len(amendments) > 1:
                conflicting += len(members)
                evidence.extend(
                    _b3_event_evidence_from_row(member, status="conflicting")
                    for member in members
                )
                continue

            for index, member in enumerate(members):
                status = (
                    "ignored"
                    if kind not in _EXCHANGE_RATIO and index == 0
                    else "deduplicated"
                    if index > 0
                    else "accepted"
                )
                evidence.append(_b3_event_evidence_from_row(member, status=status))
            if kind not in _EXCHANGE_RATIO:
                continue
            factor = members[0].factor
            ratio = _EXCHANGE_RATIO[kind](factor)
            if ratio <= 0:
                continue
            actions.append(
                ExchangeAction(
                    effective=members[0].last_date_prior + timedelta(days=1),
                    approval_date=approval,
                    ratio=ratio,
                )
            )

        if validation is not None:
            evidence.extend(_validation_event_evidence(validation))
        observations = validation.get("observations") if validation else None
        reconciliation = B3CapitalEventReconciliation(
            fetched=_observation_int(observations, "fetched", fetched),
            accepted=_observation_int(observations, "accepted", len(rows)),
            rejected=_observation_int(observations, "rejected", rejected),
            deduplicated=_observation_int(
                observations, "deduplicated", exact_duplicates
            ),
            conflicting=_observation_int(observations, "conflicting", conflicting),
            rows=tuple(sorted(evidence, key=_b3_event_evidence_sort_key)),
        )
        if not _capital_validation_is_usable(validation):
            actions = []
        return _ExchangeEventReading(tuple(actions), reconciliation)

    async def _latest_capital_validation(
        self, ticker: str
    ) -> Mapping[str, object] | None:
        """Read the newest B3 capital-event batch decision for this root."""
        if self._validations is None:
            return None
        root = ticker.strip().upper()[:4]
        return await self._validations.find_one(
            {
                "source": "b3",
                "module": CAPITAL_EVENT_B3_MODULE,
                "batch": f"GetListedSupplementCompany:{root}",
            },
            sort=[("recorded_at", -1)],
        )

    async def restatement_timeline(self, ticker: str) -> tuple[RestatementStep, ...]:
        """The dated share-base moves ``counts`` restates by — see the port.

        Read by the price side, which must divide by exactly these because the
        source publishes the price **as traded**.
        Same inputs and same chain as ``counts``, deliberately: a price adjusted by
        a *better* factor than the count it multiplies would break the very
        invariance that keeps the cap right. What the price adds is the date each
        move happened on, which a yearly count series has no use for.
        """
        by_year = await self._by_year(ticker)
        return restatement_timeline(*await self._restatement_inputs(ticker, by_year))

    async def _session_changes(
        self, ticker: str, by_year: Mapping[int, ShareCounts]
    ) -> tuple[BaseChange, ...]:
        """The base changes B3's tape carries over the years the counts cover.

        Bounded by the filed years and one beyond them, because an action is
        reported by the *following* year's FRE: BBAS3's April 2024 split is first
        counted by the 2023 form, so a chain that stopped at 2023 would never be
        offered the session it happened on.
        """
        if self._base_changes is None or not by_year:
            return ()
        years = range(min(by_year), max(by_year) + 2)
        return tuple(await self._base_changes.base_changes(ticker, tuple(years)))

    async def _factor(
        self, ticker: str, by_year: dict[int, ShareCounts], served: int
    ) -> Decimal:
        factors = await self._factor_cache.get(
            ticker, lambda: self._read_factors(ticker, by_year)
        )
        return factors.get(served, Decimal(1))

    async def _read_factors(
        self, ticker: str, by_year: dict[int, ShareCounts]
    ) -> dict[int, Decimal]:
        return restatement_factors(*await self._restatement_inputs(ticker, by_year))

    async def _restatement_inputs(
        self, ticker: str, by_year: dict[int, ShareCounts]
    ) -> _RestatementInputs:
        return await self._restatement_cache.get(
            ticker, lambda: self._read_restatement_inputs(ticker, by_year)
        )

    async def _read_restatement_inputs(
        self, ticker: str, by_year: dict[int, ShareCounts]
    ) -> _RestatementInputs:
        """The four readings the restatement takes, in the order both entries use.

        Both of B3's records are among them because they now bear on the *ratio*
        and not only on the date: a gap holding an action and an issuance leaves
        the counts dirty, and it takes a second witness to say an action was in
        there — the feed where its factors reconcile with the move,
        the tape where they do not.
        """
        return (
            {y: c.total for y, c in by_year.items() if c.total is not None},
            await self._composition_units_series(ticker, by_year),
            await self._declared_actions(ticker),
            await self._session_changes(ticker, by_year),
            await self._exchange_actions(ticker),
        )

    async def _declared_actions(self, ticker: str) -> tuple[CorporateAction, ...]:
        return await self._action_cache.get(
            ticker, lambda: self._read_declared_actions(ticker)
        )

    async def _read_declared_actions(self, ticker: str) -> tuple[CorporateAction, ...]:
        """The corporate actions the company declared to CVM, deduplicated.

        Every later FRE restates the whole history, so the mirror holds the same
        event once per year it was filed in. An event is identified by
        its approval date and type; the highest ``version`` of it wins, the same
        rule the capital rows use.
        """
        cursor = self._collection.find(
            mirror_filter(ticker, self._registrant, module=CAPITAL_EVENT_MODULE)
        ).sort("fetched_at", 1)
        best: dict[tuple[str, str], tuple[int, CorporateAction]] = {}
        async for document in cursor:
            payload = document.get("payload")
            if not isinstance(payload, Mapping):
                continue
            approval = payload.get("approval_date")
            kind = payload.get("event_type")
            before = _dec(payload.get("total_before"))
            after = _dec(payload.get("total_after"))
            if not isinstance(approval, str) or not isinstance(kind, str):
                continue
            if before is None or after is None:
                continue
            version = payload.get("version")
            rank = version if isinstance(version, int) else 0
            key = (approval, kind)
            if key in best and rank < best[key][0]:
                continue
            best[key] = (
                rank,
                CorporateAction(
                    approval_date=approval,
                    kind=kind,
                    common_before=_dec(payload.get("common_before")),
                    common_after=_dec(payload.get("common_after")),
                    preferred_before=_dec(payload.get("preferred_before")),
                    preferred_after=_dec(payload.get("preferred_after")),
                    total_before=before,
                    total_after=after,
                ),
            )
        return tuple(action for _rank, action in best.values())

    async def _composition(self, ticker: str, year: int) -> CapitalComposition | None:
        if not await self._fre_by_year(ticker):
            statements = await self._statement_capital(ticker)
            served = _served_year(statements, ticker, year, "statement capital")
            return None if served is None else statements[served].composition
        compositions = await self._compositions(ticker)
        served = _served_year(compositions, ticker, year, "composition")
        return None if served is None else compositions[served]

    async def _by_year(self, ticker: str) -> dict[int, ShareCounts]:
        filed = await self._fre_by_year(ticker)
        if filed:
            return filed
        return {
            year: reading.issued or ShareCounts()
            for year, reading in (await self._statement_capital(ticker)).items()
        }

    async def _fre_by_year(self, ticker: str) -> dict[int, ShareCounts]:
        return {
            year: filed.counts
            for year, filed in (await self._filed_capital(ticker)).items()
        }

    async def _filed_capital(self, ticker: str) -> dict[int, _FiledCapital]:
        return await self._fre_cache.get(
            ticker, lambda: self._read_filed_capital(ticker)
        )

    async def _read_filed_capital(self, ticker: str) -> dict[int, _FiledCapital]:
        """The capital composition that supersedes the rest, per year.

        Two filed facts order the candidates, in this order:

        * ``version`` — the mirror holds every FRE amendment, so
          ingestion time is not enough: the highest amendment stands, whenever it
          happened to be ingested.
        * ``approval_date`` — *within* an amendment, the member is a history of
          capital events, and several of its rows are paid-in. SANEPAR's 2021 FRE
          files the 2020 split (1.51 bn shares) next to two 2016 approvals (503 M);
          the company's capital is the one most recently approved. Picking by
          cursor order instead served SANEPAR's 2016 capital, pricing the company
          at a third of its size (#86).

        ``fetched_at`` only breaks a tie between two copies of the same row. An
        undated row (mirrored before #86) sorts below every dated one, so a stale
        copy in the append-only mirror can never win.

        A company can stop filing its paid-in capital: Marfrig's FREs since 2023
        carry only the issued row, and serving its 2022 count instead priced MBRF3
        at half its size. When the newest amendment has no paid-in row, its other
        rows are read by ``_fallback_capital``.
        """
        cursor = self._collection.find(
            mirror_filter(ticker, self._registrant, module=CAPITAL_MODULE)
        ).sort("fetched_at", 1)
        by_year: dict[int, _FiledCapital] = {}
        best: dict[int, tuple[int, str]] = {}
        fallback: dict[int, list[Mapping[str, Any]]] = {}
        async for document in cursor:
            payload = document.get("payload")
            if not isinstance(payload, Mapping):
                continue
            year = _year_of(payload.get("reference_date"))
            if year is None:
                continue
            rank = _rank(payload)
            # Rows mirrored without a type predate the field and are all paid-in.
            if payload.get("capital_type", _PAID_IN_CAPITAL) != _PAID_IN_CAPITAL:
                fallback.setdefault(year, []).append(payload)
                continue
            if year in best and rank < best[year]:
                continue
            counts = _fre_counts(payload)
            if counts is None:
                continue
            best[year] = rank
            by_year[year] = _FiledCapital(counts)
        for year, rows in fallback.items():
            newest = max(_rank(row)[0] for row in rows)
            if year in best and best[year][0] >= newest:
                continue
            selected = _fallback_capital(
                [row for row in rows if _rank(row)[0] == newest],
                (await self._statement_capital(ticker)).get(year),
            )
            if selected is None:
                logger.warning(
                    "%s filed no paid-in capital in %d and no statement confirms "
                    "the issued or subscribed count",
                    ticker,
                    year,
                )
                continue
            by_year[year] = selected
        return by_year

    async def _statement_capital(self, ticker: str) -> dict[int, _StatementCapital]:
        return await self._statement_cache.get(
            ticker, lambda: self._read_statement_capital(ticker)
        )

    async def _read_statement_capital(
        self, ticker: str
    ) -> dict[int, _StatementCapital]:
        cursor = self._collection.find(
            mirror_filter(ticker, self._registrant, module=TREASURY_MODULE)
        ).sort("fetched_at", 1)
        payloads: dict[int, Mapping[str, Any] | None] = {}
        best: dict[int, tuple[date, int]] = {}
        for_statement = (
            "cnpj",
            "common_shares",
            "preferred_shares",
            "total_shares",
            "treasury_common_shares",
            "treasury_preferred_shares",
            "treasury_total_shares",
        )
        async for document in cursor:
            payload = document.get("payload")
            if not isinstance(payload, Mapping):
                continue
            try:
                reference = date.fromisoformat(str(payload.get("reference_date")))
            except ValueError:
                continue
            version = payload.get("version")
            if not isinstance(version, int) or isinstance(version, bool) or version < 1:
                continue
            year = reference.year
            rank = (reference, version)
            if year in best and rank < best[year]:
                continue
            if year in best and rank == best[year]:
                prior = payloads[year]
                if prior is None or any(
                    prior.get(field) != payload.get(field) for field in for_statement
                ):
                    payloads[year] = None
                continue
            best[year] = rank
            payloads[year] = payload
        actions = await self._declared_actions(ticker)
        anchors = tuple(
            total
            for action in actions
            for total in (action.total_before, action.total_after)
        )
        anchor_evidence = tuple(
            f"cvm_capital_event={action.approval_date}:{action.kind}:"
            f"before={action.total_before}:after={action.total_after}"
            for action in actions
        )
        readings: dict[int, _StatementCapital] = {}
        for year, payload in payloads.items():
            reference, version = best[year]
            composition = None if payload is None else _statement_composition(payload)
            total = None if composition is None else composition.issued_total
            scale = None if total is None else statement_share_scale(total, anchors)
            issued = None if payload is None else _statement_issued(payload, scale)
            status = (
                "conflicting_statement_capital"
                if payload is None
                else "unresolved_statement_scale"
                if scale is None
                else "incomplete_statement_capital"
                if issued is None
                else "resolved"
            )
            readings[year] = _StatementCapital(
                reference,
                version,
                issued,
                composition,
                scale,
                status,
                anchor_evidence,
                payload,
            )
        return readings

    async def _compositions(self, ticker: str) -> dict[int, CapitalComposition]:
        return await self._composition_cache.get(
            ticker, lambda: self._read_compositions(ticker)
        )

    async def _read_compositions(self, ticker: str) -> dict[int, CapitalComposition]:
        """The statements' capital composition — the treasury side — per year.

        The mirror holds one per filed period, so a year has the DFP's
        year-end row *and* the three ITR quarters. The **latest reference date**
        within the year wins: for a closed year that is the DFP's 31-Dec row, and
        for the current year it is the freshest quarter — which is what the live TTM
        wants. ``version`` breaks a tie between two filings of the same period.
        """
        cursor = self._collection.find(
            mirror_filter(ticker, self._registrant, module=TREASURY_MODULE)
        ).sort("fetched_at", 1)
        by_year: dict[int, CapitalComposition] = {}
        best: dict[int, tuple[str, int]] = {}
        async for document in cursor:
            payload = document.get("payload")
            if not isinstance(payload, Mapping):
                continue
            reference_date = payload.get("reference_date")
            year = _year_of(reference_date)
            if year is None or not isinstance(reference_date, str):
                continue
            version = payload.get("version")
            rank = (reference_date, version if isinstance(version, int) else 0)
            if year in best and rank < best[year]:
                continue
            best[year] = rank
            by_year[year] = CapitalComposition(
                issued_total=_positive(payload.get("total_shares")),
                # Zero is a fact here, not an absence: it is how a company with no
                # buyback files the row. Only a missing key reads as unknown.
                treasury_common=_dec(payload.get("treasury_common_shares")),
                treasury_preferred=_dec(payload.get("treasury_preferred_shares")),
                treasury_total=_dec(payload.get("treasury_total_shares")),
            )
        return by_year

    async def _composition_units_series(
        self, ticker: str, issued_by_year: dict[int, ShareCounts]
    ) -> list[Decimal]:
        """The composition's issued totals per filed period, units-scale rows only.

        Feeds the composite-split detection. The **full quarter-by-quarter**
        series, not the latest-per-year one: a split and a same-year cancellation
        only separate at quarter granularity (VIVT3's 2:1 shows between 2025-Q1 and
        2025-Q2, where the FRE year already fuses them). Each period's scale is
        reconciled against that year's FRE total and a thousands-scale
        row is dropped — its rounding forbids the exact-to-the-share ratio the
        detection depends on (LREN3's buyback would round to a false 19/20).
        """
        cursor = self._collection.find(
            mirror_filter(ticker, self._registrant, module=TREASURY_MODULE)
        ).sort("fetched_at", 1)
        best: dict[str, tuple[int, Decimal]] = {}  # reference_date -> (version, total)
        async for document in cursor:
            payload = document.get("payload")
            if not isinstance(payload, Mapping):
                continue
            reference_date = payload.get("reference_date")
            total = _positive(payload.get("total_shares"))
            if not isinstance(reference_date, str) or total is None:
                continue
            version = payload.get("version")
            rank = version if isinstance(version, int) else 0
            if reference_date in best and rank < best[reference_date][0]:
                continue
            best[reference_date] = (rank, total)
        series: list[Decimal] = []
        for reference_date in sorted(best):
            year = _year_of(reference_date)
            filed = issued_by_year.get(year) if year is not None else None
            if filed is None or filed.total is None:
                continue
            total = best[reference_date][1]
            if filed_scale(filed.total, total) == Decimal(1):  # units, not thousands
                series.append(total)
        return series


def _capital_action_evidence(action: CorporateAction) -> CapitalActionEvidence:
    """Convert the restatement input into persistence-safe financial evidence."""
    return CapitalActionEvidence(
        approval_date=action.approval_date,
        kind=action.kind,
        common_before=action.common_before,
        common_after=action.common_after,
        preferred_before=action.preferred_before,
        preferred_after=action.preferred_after,
        total_before=action.total_before,
        total_after=action.total_after,
    )


def _exchange_event_row(payload: Mapping[str, Any]) -> _ExchangeEventRow | None:
    """Parse one mirrored B3 row while keeping its source identity fields."""
    approval_raw = _text(payload.get("approval_date") or payload.get("approvedOn"))
    last_prior_raw = _text(
        payload.get("last_date_prior") or payload.get("lastDatePrior")
    )
    kind = _upper(payload.get("event_type") or payload.get("label"))
    factor_raw = _text(payload.get("factor"))
    approval = _br_date(approval_raw)
    last_prior = _br_date(last_prior_raw)
    factor = _br_decimal(factor_raw)
    if not kind or approval is None or last_prior is None or factor is None:
        return None
    if factor <= 0:
        return None
    return _ExchangeEventRow(
        source_identity=_source_identity(payload),
        approval_date=approval.isoformat(),
        approval_date_raw=approval_raw,
        kind=kind,
        factor=factor,
        factor_raw=factor_raw,
        last_date_prior=last_prior,
        last_date_prior_raw=last_prior_raw,
        isin_code=_text(payload.get("isin_code") or payload.get("isinCode")),
        asset_issued=_text(payload.get("asset_issued") or payload.get("assetIssued")),
        remarks=_text(payload.get("remarks")),
    )


def _source_identity(payload: Mapping[str, Any]) -> str:
    """Build a stable identity for an exact mirrored B3 row."""
    return json.dumps(
        {str(key): value for key, value in payload.items()},
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    )


def _b3_event_evidence(
    payload: Mapping[str, Any], *, status: str
) -> B3CapitalEventEvidence:
    """Convert raw or normalized B3 fields into persistence-safe evidence."""
    return B3CapitalEventEvidence(
        status=status,
        approval_date=_text(payload.get("approval_date") or payload.get("approvedOn")),
        kind=_text(payload.get("event_type") or payload.get("label")),
        factor=_text(payload.get("factor")),
        last_date_prior=_text(
            payload.get("last_date_prior") or payload.get("lastDatePrior")
        ),
        isin_code=_text(payload.get("isin_code") or payload.get("isinCode")),
        asset_issued=_text(payload.get("asset_issued") or payload.get("assetIssued")),
        remarks=_text(payload.get("remarks")),
    )


def _b3_event_evidence_from_row(
    row: _ExchangeEventRow, *, status: str
) -> B3CapitalEventEvidence:
    return B3CapitalEventEvidence(
        status=status,
        approval_date=row.approval_date_raw,
        kind=row.kind,
        factor=row.factor_raw,
        last_date_prior=row.last_date_prior_raw,
        isin_code=row.isin_code,
        asset_issued=row.asset_issued,
        remarks=row.remarks,
    )


def _validation_event_evidence(
    validation: Mapping[str, object],
) -> tuple[B3CapitalEventEvidence, ...]:
    """Keep source-side rejected, duplicate, and conflict rows in provenance."""
    evidence = validation.get("evidence")
    if not isinstance(evidence, Mapping):
        return ()
    result: list[B3CapitalEventEvidence] = []
    for key, status in (
        ("rejected_rows", "rejected"),
        ("deduplicated_rows", "deduplicated"),
    ):
        raw_rows = evidence.get(key)
        if not isinstance(raw_rows, list):
            continue
        for item in raw_rows:
            if not isinstance(item, Mapping):
                continue
            raw = item.get("raw")
            if isinstance(raw, Mapping):
                result.append(_b3_event_evidence(raw, status=status))
    conflicts = evidence.get("conflicting_rows")
    if isinstance(conflicts, list):
        for group in conflicts:
            if not isinstance(group, Mapping):
                continue
            rows = group.get("rows")
            if not isinstance(rows, list):
                continue
            for item in rows:
                if not isinstance(item, Mapping):
                    continue
                raw = item.get("raw")
                if isinstance(raw, Mapping):
                    result.append(_b3_event_evidence(raw, status="conflicting"))
    return tuple(result)


def _b3_event_evidence_sort_key(
    evidence: B3CapitalEventEvidence,
) -> tuple[str, str, str, str, str, str, str]:
    return (
        evidence.approval_date,
        evidence.kind,
        evidence.factor,
        evidence.last_date_prior,
        evidence.isin_code,
        evidence.asset_issued,
        evidence.status,
    )


def _observation_int(observations: object, key: str, default: int) -> int:
    if not isinstance(observations, Mapping):
        return default
    value = observations.get(key)
    return value if isinstance(value, int) else default


def _capital_validation_is_usable(validation: Mapping[str, object] | None) -> bool:
    """Fail closed only when a durable validation decision exists."""
    if validation is None:
        return True
    if validation.get("status") != "accepted":
        return False
    observations = validation.get("observations")
    if not isinstance(observations, Mapping):
        return False
    if observations.get("coverage_established") is False:
        return False
    for key in ("rejected", "conflicting"):
        value = observations.get(key)
        if isinstance(value, int) and value > 0:
            return False
    return True
