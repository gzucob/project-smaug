"""The computed indicators (Phase 2 output).

Pure value object. Every field is ``Decimal | None`` — ``None`` is meaningful,
never zero — and ``null_reasons`` names *why* each null is null (#30), as a
parallel map rather than a sentinel inside the ``Decimal | None`` fields: a
sentinel would poison every consumer's arithmetic, while an absent key degrades
to the old behaviour. Ratios are fractions (0.18 = 18%), not percentages, so
the presentation layer decides formatting.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from smaug.analysis.domain.financials import (
        Cpc41WindowProvenance,
        SourceAccountEvidence,
    )


LEGACY_CALCULATION_CONTRACT = "legacy_unversioned"
EQUIVALENT_EVIDENCE_V1 = "equivalent_evidence_v1"
EQUIVALENT_EVIDENCE_V2 = "equivalent_evidence_v2"
EQUIVALENT_EVIDENCE_V3 = "equivalent_evidence_v3"
CLOSING_CAPITAL_V1 = "closing_capital_v1"
SIMPLIFIED_INDICATORS_V1 = "simplified_indicators_v1"
CASH_FLOW_INDICATORS_V1 = "cash_flow_indicators_v1"
GENERAL_INDICATORS_V1 = "general_indicators_v1"
SECURITY_GOVERNANCE_V1 = "security_governance_v1"
# Change the version whenever stored results must be recalculated: a formula
# change, a new indicator, or a reader fix that leaves wrong values, dividends or
# shareholder compositions in existing installations. Append the replaced version
# to the previous ones, so installations using it still receive the release.
CALCULATION_CONTRACT_VERSION = "last_traded_price_v1"
PREVIOUS_CALCULATION_CONTRACTS: tuple[str, ...] = ()
# Compatibility filters for historical JSON; these are no longer indicators.
RETIRED_SECTOR_INDICATORS = frozenset(
    {
        "net_interest_margin",
        "efficiency_ratio",
        "cost_of_risk",
        "loss_ratio",
        "combined_ratio",
    }
)
RETIRED_SECTOR_INPUTS = frozenset(
    {
        "bank_interest_result_annualized",
        "average_earning_assets",
        "bank_efficiency_expenses",
        "bank_efficiency_income",
        "credit_loss_expense_annualized",
        "average_credit_portfolio",
        "bank_net_interest",
        "bank_earning_assets",
        "bank_operating_expenses",
        "bank_operating_income",
        "bank_credit_loss",
        "bank_gross_credit",
        "bank_gross_credit_with_leases",
        "earned_premium",
        "claims_incurred",
        "acquisition_costs",
        "insurance_admin_expenses",
        "insurance_underwriting_activity",
    }
)


def is_retired_sector_input(name: str) -> bool:
    """Identify old source-account roots, including dated TTM dependencies."""
    return name.split("[", 1)[0] in RETIRED_SECTOR_INPUTS


LEGACY_INDICATOR_NAMES = frozenset({"eps_basic_market", "pe_basic_market"})


class NullReason(StrEnum):
    """Why an indicator is null — the enumerable cause vocabulary of #30.

    Root causes, keyed on the *accounting regime* (what the company
    actually files) rather than the ``Sector`` enum:

    * ``INAPPLICABLE_REGIME`` — economically meaningless under the filer's
      regime (net debt for a bank: deposits are input, not borrowing).
    * ``SOURCE_ACCOUNT_UNMAPPED`` — our mapper deliberately never reads the
      account for this regime; computable in principle, not implemented.
    * ``SOURCE_ACCOUNT_ABSENT`` — we looked for the account and the filing has
      no such line (e.g. no dividend outflow in the DFC that year).
    * ``MISSING_REGULATORY_DISCLOSURE`` — the formula needs a public
      regulator/issuer disclosure outside the CVM structured statements, such as
      average earning assets and a bank's complete efficiency perimeter. No
      closing-balance or partial-account approximation substitutes for it.
    * ``PARTIAL_REGULATORY_DISCLOSURE`` / ``INCOMPATIBLE_REGULATORY_DISCLOSURE``
      — a bank disclosure provides only one side of a required pair, or its
      source metadata cannot prove the same period/perimeter/basis.
    * ``INCOMPLETE_DEBT_COVERAGE`` — the balance sheet does not establish a
      complete interest-bearing-liability perimeter. An absent borrowing line is
      not evidence of zero debt, and an undecomposed generic financial-liability
      bucket is not silently promoted to debt.
    * ``MISSING_PRICE`` / ``PRICE_SYMBOL_NOT_FOUND`` /
      ``PRICE_SOURCE_UNAVAILABLE`` / ``PRICE_SOURCE_MALFORMED`` /
      ``PRICE_SOURCE_TIMEOUT`` / ``MISSING_SHARE_COUNT`` /
      ``MISSING_UNIT_COMPOSITION`` / ``MISSING_TREASURY_COMPOSITION`` /
      ``UNRESOLVED_SHARE_CLASS`` / ``MISSING_ECONOMIC_RIGHTS`` /
      ``MISSING_PRIOR_PERIOD`` —
      an upstream input from another source is missing (the quote series, the
      FRE share count, the prior year's ingestion), split so a report can say
      *which*. ``MISSING_PRICE`` is the *transient* price miss (no session for
      that year); ``PRICE_SYMBOL_NOT_FOUND`` is its non-transient sibling — the
      series does not carry the code at all (a delisting, or a rename #193), so
      the null is structural, not a passing outage (#64). The three
      ``PRICE_SOURCE_*`` causes distinguish an unavailable archive, malformed
      content, and a timeout.
      ``NOT_YET_LISTED`` is the third, at the other end of the timeline: the
      period *precedes the instrument's first trade*, so no source will ever fill
      it — CXSE3 listed in 2021 and the SAPR11 unit did not exist before 2017,
      yet extending the history to 2015 (#63) produced rows for both (#153). It
      is a fact about the world rather than a gap of ours, and it is the only
      price cause that is *deliberate*: the others are worth chasing, this one
      is not.
    * ``INSUFFICIENT_COMPARABLE_HISTORY`` — fewer than two comparable closed
      exercises exist within the maximum five-year CAGR window. Intermediate
      gaps do not prevent endpoint compounding; the actual interval is used.
    * ``PRIOR_PERIOD_OUTSIDE_SOURCE_HISTORY`` — the immediately preceding
      comparable exercise predates CVM's structured-statement history. The
      primary filing source cannot supply it, as distinct from a mirrored period
      that is missing and can be reacquired.
    * ``ZERO_DENOMINATOR`` — every input is present, but the ratio is undefined
      because its denominator is zero (a holding filing revenue = 0 nulls
      P/Receita and the margins; a year with ~zero earnings nulls P/E, payout).
      The arithmetic dead-end, named rather than left unclassified.
    * ``NON_POSITIVE_ENDPOINT`` — ``ZERO_DENOMINATOR``'s sibling for a
      compounded rate (#144). A CAGR raises the ratio of its two endpoints to a
      fractional power, which has no real value unless *both* endpoints are
      positive: a company that lost money in the first year of the window has no
      compounded growth rate, and two negative endpoints would report a
      deepening loss as growth. Distinct from a zero denominator because the
      inputs are present and well-formed — it is the arithmetic, not the data,
      that runs out.

    A null with no recorded reason is *unclassified* — a reportable status of
    its own (#47). ``smaug doctor --all`` gates this across the exchange; formula
    and reconciliation tests independently protect non-null values.
    """

    INAPPLICABLE_REGIME = "inapplicable_regime"
    CURRENT_ONLY_INDICATOR = "current_only_indicator"
    SOURCE_ACCOUNT_UNMAPPED = "source_account_unmapped"
    SOURCE_ACCOUNT_ABSENT = "source_account_absent"
    MISSING_PRICE = "missing_price"
    PRICE_SYMBOL_NOT_FOUND = "price_symbol_not_found"
    PRICE_SOURCE_UNAVAILABLE = "price_source_unavailable"
    PRICE_SOURCE_MALFORMED = "price_source_malformed"
    PRICE_SOURCE_TIMEOUT = "price_source_timeout"
    NOT_YET_LISTED = "not_yet_listed"
    MISSING_SHARE_COUNT = "missing_share_count"
    MISSING_UNIT_COMPOSITION = "missing_unit_composition"
    MISSING_TREASURY_COMPOSITION = "missing_treasury_composition"
    UNRESOLVED_SHARE_CLASS = "unresolved_share_class"
    MISSING_REGULATORY_DISCLOSURE = "missing_regulatory_disclosure"
    MISSING_TAG_ALONG_EVIDENCE = "missing_tag_along_evidence"
    UNRESOLVED_TAG_ALONG_CLASSES = "unresolved_tag_along_classes"
    CONFLICTING_TAG_ALONG_EVIDENCE = "conflicting_tag_along_evidence"
    PARTIAL_REGULATORY_DISCLOSURE = "partial_regulatory_disclosure"
    INCOMPATIBLE_REGULATORY_DISCLOSURE = "incompatible_regulatory_disclosure"
    INCOMPLETE_DEBT_COVERAGE = "incomplete_debt_coverage"
    MISSING_CPC41_DISCLOSURE = "missing_cpc41_disclosure"
    MISSING_WEIGHTED_AVERAGE_SHARES = "missing_weighted_average_shares"
    MISSING_ECONOMIC_RIGHTS = "missing_economic_rights"
    MISSING_CASH_DISTRIBUTIONS = "missing_cash_distributions"
    MISSING_CASH_DISTRIBUTION_VALUE = "missing_cash_distribution_value"
    MISSING_PRIOR_PERIOD = "missing_prior_period"
    INSUFFICIENT_COMPARABLE_HISTORY = "insufficient_comparable_history"
    PRIOR_PERIOD_OUTSIDE_SOURCE_HISTORY = "prior_period_outside_source_history"
    ZERO_DENOMINATOR = "zero_denominator"
    NON_POSITIVE_ENDPOINT = "non_positive_endpoint"


class NullDisposition(StrEnum):
    """Stable product-level disposition for a named null.

    ``NullReason`` remains the diagnostic vocabulary and is intentionally more
    specific.  A disposition is the coarser answer a report or consumer needs:
    whether a null is inapplicable, an arithmetic dead-end, a disclosure that
    the primary source does not provide, a gap that can be investigated, or a
    historical period that did not exist.  The aliases keep the longer wording
    used in the issue contract available without creating extra categories.
    """

    INAPPLICABLE = "inapplicable"
    MATHEMATICALLY_UNDEFINED = "mathematically_undefined"
    PRIMARY_SOURCE_UNAVAILABLE = "primary_source_unavailable"
    RECOVERABLE_GAP = "recoverable_gap"
    HISTORICAL_PERIOD_DOES_NOT_EXIST = "historical_period_does_not_exist"

    # Descriptive aliases for callers that prefer the issue's wording.  They
    # are aliases, not additional dispositions, so exhaustive iteration remains
    # exactly five values.
    LEGITIMATE_INAPPLICABILITY = "inapplicable"
    PRIMARY_SOURCE_DISCLOSURE_UNAVAILABLE = "primary_source_unavailable"
    RECOVERABLE_SOURCE_GAP = "recoverable_gap"
    HISTORICAL_PERIOD_NOT_EXIST = "historical_period_does_not_exist"


# Keep this table adjacent to the enum: adding a NullReason without choosing a
# report disposition must fail loudly rather than silently becoming a sixth,
# unstable bucket.  ``MappingProxyType`` prevents callers from changing the
# product contract at runtime.
NULL_DISPOSITION_BY_REASON = MappingProxyType(
    {
        # A formula has no economic meaning under the filed regime.
        NullReason.INAPPLICABLE_REGIME: NullDisposition.INAPPLICABLE,
        NullReason.CURRENT_ONLY_INDICATOR: NullDisposition.INAPPLICABLE,
        # Inputs are present, but the requested arithmetic has no real result.
        NullReason.ZERO_DENOMINATOR: NullDisposition.MATHEMATICALLY_UNDEFINED,
        NullReason.NON_POSITIVE_ENDPOINT: NullDisposition.MATHEMATICALLY_UNDEFINED,
        # The applicable primary disclosure is absent or cannot prove the
        # required perimeter/basis.  There is no safe value to reconstruct.
        NullReason.SOURCE_ACCOUNT_ABSENT: NullDisposition.PRIMARY_SOURCE_UNAVAILABLE,
        NullReason.MISSING_TAG_ALONG_EVIDENCE: (
            NullDisposition.PRIMARY_SOURCE_UNAVAILABLE
        ),
        NullReason.UNRESOLVED_TAG_ALONG_CLASSES: (
            NullDisposition.PRIMARY_SOURCE_UNAVAILABLE
        ),
        NullReason.CONFLICTING_TAG_ALONG_EVIDENCE: (
            NullDisposition.PRIMARY_SOURCE_UNAVAILABLE
        ),
        NullReason.MISSING_REGULATORY_DISCLOSURE: (
            NullDisposition.PRIMARY_SOURCE_UNAVAILABLE
        ),
        NullReason.PARTIAL_REGULATORY_DISCLOSURE: (
            NullDisposition.PRIMARY_SOURCE_UNAVAILABLE
        ),
        NullReason.INCOMPATIBLE_REGULATORY_DISCLOSURE: (
            NullDisposition.PRIMARY_SOURCE_UNAVAILABLE
        ),
        NullReason.INCOMPLETE_DEBT_COVERAGE: (
            NullDisposition.PRIMARY_SOURCE_UNAVAILABLE
        ),
        NullReason.MISSING_CPC41_DISCLOSURE: NullDisposition.PRIMARY_SOURCE_UNAVAILABLE,
        NullReason.MISSING_WEIGHTED_AVERAGE_SHARES: (
            NullDisposition.PRIMARY_SOURCE_UNAVAILABLE
        ),
        NullReason.PRIOR_PERIOD_OUTSIDE_SOURCE_HISTORY: (
            NullDisposition.PRIMARY_SOURCE_UNAVAILABLE
        ),
        # These are source, mapping, identity, continuity, or acquisition gaps
        # that can be revisited without changing the accounting formula.  The
        # Generic missing_prior_period stays here until persisted evidence can
        # safely distinguish its one-period accounting/window causes.
        NullReason.SOURCE_ACCOUNT_UNMAPPED: NullDisposition.RECOVERABLE_GAP,
        NullReason.MISSING_PRICE: NullDisposition.RECOVERABLE_GAP,
        NullReason.PRICE_SYMBOL_NOT_FOUND: NullDisposition.RECOVERABLE_GAP,
        NullReason.PRICE_SOURCE_UNAVAILABLE: NullDisposition.RECOVERABLE_GAP,
        NullReason.PRICE_SOURCE_MALFORMED: NullDisposition.RECOVERABLE_GAP,
        NullReason.PRICE_SOURCE_TIMEOUT: NullDisposition.RECOVERABLE_GAP,
        NullReason.MISSING_SHARE_COUNT: NullDisposition.RECOVERABLE_GAP,
        NullReason.MISSING_UNIT_COMPOSITION: NullDisposition.RECOVERABLE_GAP,
        NullReason.MISSING_TREASURY_COMPOSITION: NullDisposition.RECOVERABLE_GAP,
        NullReason.UNRESOLVED_SHARE_CLASS: NullDisposition.RECOVERABLE_GAP,
        NullReason.MISSING_ECONOMIC_RIGHTS: NullDisposition.RECOVERABLE_GAP,
        NullReason.MISSING_CASH_DISTRIBUTIONS: NullDisposition.RECOVERABLE_GAP,
        NullReason.MISSING_CASH_DISTRIBUTION_VALUE: NullDisposition.RECOVERABLE_GAP,
        NullReason.MISSING_PRIOR_PERIOD: NullDisposition.RECOVERABLE_GAP,
        # The source cannot fill a period before the instrument first traded.
        NullReason.NOT_YET_LISTED: NullDisposition.HISTORICAL_PERIOD_DOES_NOT_EXIST,
        # The labelled historical window itself cannot yet be formed.
        NullReason.INSUFFICIENT_COMPARABLE_HISTORY: (
            NullDisposition.HISTORICAL_PERIOD_DOES_NOT_EXIST
        ),
    }
)

if set(NULL_DISPOSITION_BY_REASON) != set(NullReason):
    missing = set(NullReason) - set(NULL_DISPOSITION_BY_REASON)
    extra = set(NULL_DISPOSITION_BY_REASON) - set(NullReason)
    raise RuntimeError(
        "NullReason disposition table is not exhaustive: "
        f"missing={sorted(reason.value for reason in missing)} "
        f"extra={sorted(reason.value for reason in extra)}"
    )


def null_disposition(reason: NullReason) -> NullDisposition:
    """Return the one stable report disposition assigned to ``reason``."""
    return NULL_DISPOSITION_BY_REASON[reason]


class IndicatorTier(StrEnum):
    """How much interpretation is involved in an indicator's published value."""

    STRICT = "strict"
    MARKET_CONVENTION = "market_convention"


@dataclass(frozen=True)
class IndicatorContract:
    """Machine-readable basis metadata for market-facing indicators.

    The contract is static because it describes the formula, while the analysis
    row carries the view-specific price and share bases referenced by it. Keeping
    the two separate lets a client explain a value without inferring its meaning
    from a display label.
    """

    tier: IndicatorTier
    basis: str
    numerator: str
    denominator: str
    reference_period: str
    price_basis: str
    share_basis: str
    provenance: tuple[str, ...]


# Formula metadata from calculations predating explicit versioning. It remains
# available for historical provenance and CLI audits, never as a second result.
LEGACY_INDICATOR_CONTRACT: dict[str, IndicatorContract] = {
    "pe_basic": IndicatorContract(
        tier=IndicatorTier.STRICT,
        basis="security_cpc41",
        numerator="security_price",
        denominator="cpc41_basic_eps",
        reference_period="view_period",
        price_basis="analysis.price_basis",
        share_basis="cpc41_weighted_average_class_rights",
        provenance=("cvm", "b3"),
    ),
    "eps_basic_market": IndicatorContract(
        tier=IndicatorTier.MARKET_CONVENTION,
        basis="security_market_convention",
        numerator="annualized_attributable_net_income",
        denominator="closing_outstanding_shares",
        reference_period="view_period",
        price_basis="not_applicable",
        share_basis="analysis.share_count_basis",
        provenance=("cvm",),
    ),
    "pe_basic_market": IndicatorContract(
        tier=IndicatorTier.MARKET_CONVENTION,
        basis="security_market_convention",
        numerator="security_price",
        denominator="market_convention_basic_eps",
        reference_period="view_period",
        price_basis="analysis.price_basis",
        share_basis="analysis.share_count_basis",
        provenance=("cvm", "b3"),
    ),
    "pe_diluted": IndicatorContract(
        tier=IndicatorTier.STRICT,
        basis="security_cpc41",
        numerator="security_price",
        denominator="cpc41_diluted_eps",
        reference_period="view_period",
        price_basis="analysis.price_basis",
        share_basis="cpc41_weighted_average_class_rights",
        provenance=("cvm", "b3"),
    ),
    "pb": IndicatorContract(
        tier=IndicatorTier.STRICT,
        basis="security_closing",
        numerator="security_price",
        denominator="closing_attributable_bvps",
        reference_period="reference_date_closing",
        price_basis="analysis.price_basis",
        share_basis="analysis.share_count_basis",
        provenance=("cvm", "b3"),
    ),
    "psr": IndicatorContract(
        tier=IndicatorTier.MARKET_CONVENTION,
        basis="company_market_convention",
        numerator="market_capitalization",
        denominator="attributable_revenue",
        reference_period="view_period",
        price_basis="analysis.price_basis",
        share_basis="listed_classes_outstanding",
        provenance=("cvm", "b3"),
    ),
    "price_to_assets": IndicatorContract(
        tier=IndicatorTier.MARKET_CONVENTION,
        basis="company_market_convention",
        numerator="market_capitalization",
        denominator="total_assets",
        reference_period="reference_date_closing",
        price_basis="analysis.price_basis",
        share_basis="listed_classes_outstanding",
        provenance=("cvm", "b3"),
    ),
    "price_to_ebit": IndicatorContract(
        tier=IndicatorTier.MARKET_CONVENTION,
        basis="company_market_convention",
        numerator="market_capitalization",
        denominator="ebit",
        reference_period="view_period",
        price_basis="analysis.price_basis",
        share_basis="listed_classes_outstanding",
        provenance=("cvm", "b3"),
    ),
    "price_to_working_capital": IndicatorContract(
        tier=IndicatorTier.MARKET_CONVENTION,
        basis="company_market_convention",
        numerator="market_capitalization",
        denominator="working_capital",
        reference_period="reference_date_closing",
        price_basis="analysis.price_basis",
        share_basis="listed_classes_outstanding",
        provenance=("cvm", "b3"),
    ),
    "dividend_yield": IndicatorContract(
        tier=IndicatorTier.STRICT,
        basis="security_b3_cash_rights",
        numerator="b3_cash_rights_per_security",
        denominator="security_price",
        reference_period="cash_rights_window",
        price_basis="analysis.price_basis",
        share_basis="b3_cash_rights_per_security",
        provenance=("b3",),
    ),
    "payout_cash_paid_in_period": IndicatorContract(
        tier=IndicatorTier.STRICT,
        basis="company_cvm_period_cash",
        numerator="cvm_dividends_paid",
        denominator="attributable_net_income",
        reference_period="view_period",
        price_basis="not_applicable",
        share_basis="not_applicable",
        provenance=("cvm",),
    ),
    "ev_ebitda": IndicatorContract(
        tier=IndicatorTier.MARKET_CONVENTION,
        basis="company_enterprise_value",
        numerator="market_capitalization_plus_net_debt_plus_nci",
        denominator="ebitda",
        reference_period="view_period",
        price_basis="analysis.price_basis",
        share_basis="listed_classes_outstanding",
        provenance=("cvm", "b3"),
    ),
    "ev_ebit": IndicatorContract(
        tier=IndicatorTier.MARKET_CONVENTION,
        basis="company_enterprise_value",
        numerator="market_capitalization_plus_net_debt_plus_nci",
        denominator="ebit",
        reference_period="view_period",
        price_basis="analysis.price_basis",
        share_basis="listed_classes_outstanding",
        provenance=("cvm", "b3"),
    ),
    "price_to_fcf": IndicatorContract(
        tier=IndicatorTier.MARKET_CONVENTION,
        basis="company_market_convention",
        numerator="market_capitalization",
        denominator="free_cash_flow",
        reference_period="view_period",
        price_basis="analysis.price_basis",
        share_basis="listed_classes_outstanding",
        provenance=("cvm", "b3"),
    ),
    "fcf_yield": IndicatorContract(
        tier=IndicatorTier.MARKET_CONVENTION,
        basis="company_market_convention",
        numerator="free_cash_flow",
        denominator="market_capitalization",
        reference_period="view_period",
        price_basis="analysis.price_basis",
        share_basis="listed_classes_outstanding",
        provenance=("cvm", "b3"),
    ),
}


# Historical formulas remain available to explain historical rows.
EQUIVALENT_INDICATOR_CONTRACT = {
    key: contract
    for key, contract in LEGACY_INDICATOR_CONTRACT.items()
    if key not in LEGACY_INDICATOR_NAMES
}
EQUIVALENT_INDICATOR_CONTRACT["pe_basic"] = replace(
    EQUIVALENT_INDICATOR_CONTRACT["pe_basic"],
    basis="security_selected_evidence",
    denominator="selected_basic_eps",
    share_basis="selected_weighted_average_class_rights",
)
INDICATOR_CONTRACT = dict(EQUIVALENT_INDICATOR_CONTRACT)
INDICATOR_CONTRACT["pe_basic"] = replace(
    INDICATOR_CONTRACT["pe_basic"],
    tier=IndicatorTier.MARKET_CONVENTION,
    basis="security_closing_capital",
    denominator="net_income_per_selected_closing_share",
    share_basis="selected_closing_total_unit_equivalent",
)


CLOSING_INDICATOR_CONTRACT = dict(INDICATOR_CONTRACT)
INDICATOR_CONTRACT["earnings_yield"] = replace(
    INDICATOR_CONTRACT["pe_basic"],
    numerator="net_income_per_selected_closing_share",
    denominator="security_price",
)


SIMPLIFIED_INDICATOR_CONTRACT = dict(INDICATOR_CONTRACT)
INDICATOR_CONTRACT["price_to_cfo"] = IndicatorContract(
    tier=IndicatorTier.MARKET_CONVENTION,
    basis="company_market_convention",
    numerator="market_capitalization",
    denominator="operating_cash_flow",
    reference_period="view_period",
    price_basis="analysis.price_basis",
    share_basis="listed_classes_outstanding",
    provenance=("cvm", "b3"),
)
INDICATOR_CONTRACT["price_to_ebitda"] = IndicatorContract(
    tier=IndicatorTier.MARKET_CONVENTION,
    basis="company_market_convention",
    numerator="market_capitalization",
    denominator="ebitda",
    reference_period="view_period",
    price_basis="analysis.price_basis",
    share_basis="listed_classes_outstanding",
    provenance=("cvm", "b3"),
)
INDICATOR_CONTRACT["ev_cfo"] = IndicatorContract(
    tier=IndicatorTier.MARKET_CONVENTION,
    basis="company_enterprise_value",
    numerator="market_capitalization_plus_net_debt_plus_nci",
    denominator="operating_cash_flow",
    reference_period="view_period",
    price_basis="analysis.price_basis",
    share_basis="listed_classes_outstanding",
    provenance=("cvm", "b3"),
)
INDICATOR_CONTRACT["ev_fcf"] = IndicatorContract(
    tier=IndicatorTier.MARKET_CONVENTION,
    basis="company_enterprise_value",
    numerator="market_capitalization_plus_net_debt_plus_nci",
    denominator="free_cash_flow",
    reference_period="view_period",
    price_basis="analysis.price_basis",
    share_basis="listed_classes_outstanding",
    provenance=("cvm", "b3"),
)
INDICATOR_CONTRACT["ev_revenue"] = IndicatorContract(
    tier=IndicatorTier.MARKET_CONVENTION,
    basis="company_enterprise_value",
    numerator="market_capitalization_plus_net_debt_plus_nci",
    denominator="revenue",
    reference_period="view_period",
    price_basis="analysis.price_basis",
    share_basis="listed_classes_outstanding",
    provenance=("cvm", "b3"),
)
INDICATOR_CONTRACT["cash_ratio"] = IndicatorContract(
    tier=IndicatorTier.STRICT,
    basis="company_closing",
    numerator="cash_and_cash_equivalents",
    denominator="current_liabilities",
    reference_period="reference_date_closing",
    price_basis="not_applicable",
    share_basis="not_applicable",
    provenance=("cvm",),
)
INDICATOR_CONTRACT["quick_ratio"] = IndicatorContract(
    tier=IndicatorTier.STRICT,
    basis="company_closing",
    numerator="current_assets_less_inventories",
    denominator="current_liabilities",
    reference_period="reference_date_closing",
    price_basis="not_applicable",
    share_basis="not_applicable",
    provenance=("cvm",),
)
INDICATOR_CONTRACT["free_float"] = IndicatorContract(
    tier=IndicatorTier.STRICT,
    basis="company_filed_distribution",
    numerator="filed_total_free_float_percent",
    denominator="one_hundred",
    reference_period="latest_filed_assembly_on_or_before_reference_date",
    price_basis="not_applicable",
    share_basis="not_applicable",
    provenance=("cvm",),
)
INDICATOR_CONTRACT["cfo_yield"] = IndicatorContract(
    tier=IndicatorTier.MARKET_CONVENTION,
    basis="company_market_convention",
    numerator="operating_cash_flow",
    denominator="market_capitalization",
    reference_period="view_period",
    price_basis="analysis.price_basis",
    share_basis="listed_classes_outstanding",
    provenance=("cvm", "b3"),
)
INDICATOR_CONTRACT["cfo_margin"] = IndicatorContract(
    tier=IndicatorTier.STRICT,
    basis="company_period_cash",
    numerator="operating_cash_flow",
    denominator="revenue",
    reference_period="view_period",
    price_basis="not_applicable",
    share_basis="not_applicable",
    provenance=("cvm",),
)
INDICATOR_CONTRACT["fcf_margin"] = IndicatorContract(
    tier=IndicatorTier.STRICT,
    basis="company_period_cash",
    numerator="free_cash_flow",
    denominator="revenue",
    reference_period="view_period",
    price_basis="not_applicable",
    share_basis="not_applicable",
    provenance=("cvm",),
)
INDICATOR_CONTRACT["cash_conversion"] = IndicatorContract(
    tier=IndicatorTier.STRICT,
    basis="company_period_cash",
    numerator="operating_cash_flow",
    denominator="attributable_net_income",
    reference_period="view_period",
    price_basis="not_applicable",
    share_basis="not_applicable",
    provenance=("cvm",),
)
INDICATOR_CONTRACT["capex_to_cfo"] = IndicatorContract(
    tier=IndicatorTier.STRICT,
    basis="company_period_cash",
    numerator="gross_acquisition_capex",
    denominator="operating_cash_flow",
    reference_period="view_period",
    price_basis="not_applicable",
    share_basis="not_applicable",
    provenance=("cvm",),
)


INDICATOR_CONTRACT["tag_along"] = IndicatorContract(
    tier=IndicatorTier.STRICT,
    basis="security_current_rights",
    numerator="resolved_tag_along_percent",
    denominator="one_hundred",
    reference_period="current_security_rights",
    price_basis="not_applicable",
    share_basis="security_class_or_unit_components",
    provenance=("cvm", "b3"),
)


def indicator_contracts(version: str) -> dict[str, IndicatorContract]:
    """Describe the formula actually used by a persisted calculation version."""
    if version in {CALCULATION_CONTRACT_VERSION, SECURITY_GOVERNANCE_V1}:
        return INDICATOR_CONTRACT
    if version in {GENERAL_INDICATORS_V1, CASH_FLOW_INDICATORS_V1}:
        return {
            key: value
            for key, value in INDICATOR_CONTRACT.items()
            if key != "tag_along"
        }
    if version == SIMPLIFIED_INDICATORS_V1:
        return SIMPLIFIED_INDICATOR_CONTRACT
    if version == CLOSING_CAPITAL_V1:
        return CLOSING_INDICATOR_CONTRACT
    if version in {
        EQUIVALENT_EVIDENCE_V1,
        EQUIVALENT_EVIDENCE_V2,
        EQUIVALENT_EVIDENCE_V3,
    }:
        return EQUIVALENT_INDICATOR_CONTRACT
    if version == LEGACY_CALCULATION_CONTRACT:
        return {
            key: contract
            for key, contract in LEGACY_INDICATOR_CONTRACT.items()
            if key not in LEGACY_INDICATOR_NAMES
        }
    # An unknown version has no verified formula metadata in this revision.
    return {}


@dataclass(frozen=True)
class Indicators:
    """Fundamental + market indicators for one ticker at one point in time."""

    # Profitability. The ratios that mix a result with a whole-firm denominator
    # are published on both statement slices: the bare name pairs the
    # controllers' result with the controllers' equity (the listed shares' own
    # return), and the ``_total`` variant pairs the consolidated total — minority
    # included — with the consolidated denominator. Per-share and cap-based
    # indicators have no ``_total`` variant: the share count and the cap are the
    # controllers' instruments, so a total numerator would mix slices.
    roe: Decimal | None = None
    roe_total: Decimal | None = None  # total net income / total equity
    roa: Decimal | None = None
    roa_total: Decimal | None = None  # total net income / total assets
    # The name states the tax model rather than presenting the 34% proxy as an
    # issuer-specific after-tax return.
    roic_statutory: Decimal | None = None
    net_margin: Decimal | None = None
    net_margin_total: Decimal | None = None  # total net income / revenue
    gross_margin: Decimal | None = None
    ebit_margin: Decimal | None = None
    ebitda_margin: Decimal | None = None
    asset_turnover: Decimal | None = None  # revenue / total assets
    # Per share
    # ``eps`` remains an internal compatibility alias. The public basic result
    # divides period net income by selected closing shares; diluted EPS remains
    # a distinct concept using the filed evidence.
    eps: Decimal | None = None
    eps_basic: Decimal | None = None
    eps_diluted: Decimal | None = None
    # Retired closing-share alternative retained only for historical reads.
    eps_basic_market: Decimal | None = None
    bvps: Decimal | None = None  # VPA — book value per share
    # Leverage / liquidity
    net_debt: Decimal | None = None
    cash_equivalents: Decimal | None = None
    current_financial_investments: Decimal | None = None
    net_debt_to_ebitda: Decimal | None = None
    net_debt_to_ebit: Decimal | None = None
    net_debt_to_equity: Decimal | None = None
    debt_to_equity: Decimal | None = None  # gross debt / equity
    # The two sit on deliberately different slices and are NOT complements: what
    # they leave between them is the minority interest, which is neither a
    # creditor's claim nor the listed shareholders'.
    liabilities_to_assets: Decimal | None = None  # (assets − equity_total) / assets
    equity_to_assets: Decimal | None = None  # controllers' equity / assets
    current_ratio: Decimal | None = None
    price_to_cfo: Decimal | None = None
    ev_cfo: Decimal | None = None
    ev_fcf: Decimal | None = None
    cash_ratio: Decimal | None = None
    quick_ratio: Decimal | None = None
    ev_revenue: Decimal | None = None
    tag_along: Decimal | None = None
    free_float: Decimal | None = None
    price_to_ebitda: Decimal | None = None
    cfo_yield: Decimal | None = None
    cfo_margin: Decimal | None = None
    fcf_margin: Decimal | None = None
    cash_conversion: Decimal | None = None
    capex_to_cfo: Decimal | None = None
    # Growth (needs a prior comparable period)
    revenue_growth: Decimal | None = None
    net_income_growth: Decimal | None = None
    # Compounded annual growth over at most five years of closed history.
    # Select the latest closed exercise and its oldest positive comparable base
    # within five years; use the actual elapsed years in the exponent. Missing
    # intermediate years do not prevent endpoint compounding. A TTM remains a
    # moving period, so its CAGR ends at the latest available closed exercise.
    revenue_cagr_5y: Decimal | None = None
    ebitda_cagr_5y: Decimal | None = None
    ebit_cagr_5y: Decimal | None = None
    net_income_cagr_5y: Decimal | None = None
    # Per-security valuation multiples. P/E uses the selected EPS; P/B
    # uses the security's own price and the documented closing BVPS allocation.
    earnings_yield: Decimal | None = None  # selected basic EPS / security price
    pe_basic: Decimal | None = None
    pe_diluted: Decimal | None = None
    pb: Decimal | None = None
    # Retired multiple paired with the historical ``eps_basic_market``.
    pe_basic_market: Decimal | None = None
    psr: Decimal | None = None  # P/Receita — price / sales
    price_to_assets: Decimal | None = None
    price_to_ebit: Decimal | None = None
    price_to_working_capital: Decimal | None = None
    # B3 cash rights per security over the view's stated ex-date window / the
    # analyzed security price on that view's stated price basis.
    dividend_yield: Decimal | None = None
    # Cash paid to controllers / net income in the same period. Payments
    # may distribute profit earned in an earlier period.
    payout_cash_paid_in_period: Decimal | None = None
    ev_ebitda: Decimal | None = None
    ev_ebit: Decimal | None = None
    # Free cash flow (CFO − capex)
    fcf: Decimal | None = None  # annualized free cash flow, in absolute reais
    price_to_fcf: Decimal | None = None
    fcf_yield: Decimal | None = None
    # Headline financials (absolute reais, the period's own figure — not
    # annualized). Persisted alongside the ratios so the front-end can chart the
    # per-year evolution of revenue / earnings / dividends, which the ratios alone
    # cannot reconstruct.
    revenue: Decimal | None = None
    costs: Decimal | None = None  # DRE 3.02, as filed
    net_income: Decimal | None = None  # controllers' slice — pairs with eps
    net_income_total: Decimal | None = None  # consolidated, minority included
    distributions_per_security: Decimal | None = None
    company_distributions_paid_in_period: Decimal | None = None
    # Balance-sheet scale (absolute reais, at the period's closing instant).
    # Persisted for the same reason as the flows above: the ratios divide the two
    # sides away, so what the company owns against what it owes cannot be
    # reconstructed from ``liabilities_to_assets`` alone. ``total_liabilities``
    # subtracts the *consolidated* equity — minority interest is equity, not
    # third-party capital. Note this differs from ``liabilities_to_assets``,
    # which subtracts the controllers' slice and so counts the minority as
    # liability; the two disagree by exactly that amount (#149).
    total_assets: Decimal | None = None
    total_liabilities: Decimal | None = None
    current_assets: Decimal | None = None
    noncurrent_assets: Decimal | None = None
    current_liabilities: Decimal | None = None
    noncurrent_liabilities: Decimal | None = None
    equity: Decimal | None = None  # controllers' slice — the bvps numerator
    equity_total: Decimal | None = None  # consolidated, minority included
    # Scale figures (absolute reais / a share count) — the market-side inputs the
    # calculator already builds its multiples from, persisted so the front-end can
    # show them at the top of a ticker page. ``market_cap`` is the sum over the
    # listed classes; ``enterprise_value`` is ``cap + net_debt +
    # non_controlling_interests`` so it matches consolidated EBIT/EBITDA;
    # ``shares`` is the filed closing count used by BVPS and market cap; it is not
    # CPC 41's weighted EPS denominator.
    market_cap: Decimal | None = None
    enterprise_value: Decimal | None = None
    non_controlling_interests: Decimal | None = None
    shares: Decimal | None = None
    # Raw-account lineage is output metadata, not an indicator cell. It is
    # intentionally excluded from ``indicator_names`` below.
    source_account_evidence: tuple[SourceAccountEvidence, ...] = ()
    # Strict CPC 41 TTM evidence is a window-level contract rather than one
    # latest-period account snapshot. It is metadata, not an indicator cell.
    cpc41_window_provenance: Cpc41WindowProvenance | None = None
    # Why each null field is null, keyed by the field's name. Only null fields
    # appear; a null field with no entry is unclassified (see ``NullReason``).
    null_reasons: Mapping[str, NullReason] = field(default_factory=dict)


def indicator_names() -> tuple[str, ...]:
    """The names of every indicator field, in declaration order.

    Derived from the dataclass so a new indicator is covered automatically —
    the coverage report (#47) enumerates exactly these, and ``null_reasons`` (the
    attribution map, not an indicator) is excluded.
    """
    return tuple(
        f.name
        for f in fields(Indicators)
        if f.name
        not in {
            "null_reasons",
            "source_account_evidence",
            "cpc41_window_provenance",
            *LEGACY_INDICATOR_NAMES,
        }
    )


def public_indicator_names() -> tuple[str, ...]:
    """Selected public indicators, excluding the retained EPS compatibility alias."""
    return tuple(name for name in indicator_names() if name != "eps")
