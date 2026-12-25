"""SQLAlchemy ORM for the derived indicators (Phase 2 persistence).

One current TTM per ticker and one current computation per closed exercise.
Recalculations atomically replace the prior result. Every indicator is a
nullable ``Numeric`` — nulls are meaningful
(not applicable to the sector, or input missing).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Index,
    Numeric,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Declarative base for the analysis schema."""


class TickerSectionRow(Base):
    """The current published result and evidence for one ticker section."""

    __tablename__ = "ticker_sections"

    section: Mapped[str] = mapped_column(String(24), primary_key=True)
    ticker: Mapped[str] = mapped_column(String(12), primary_key=True)
    payload: Mapped[dict[str, object]] = mapped_column(JSONB)


class TickerAnalysisRow(Base):
    """A computed indicator snapshot for one ticker."""

    __tablename__ = "ticker_analysis"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticker: Mapped[str] = mapped_column(String(12), index=True)
    calculation_contract_version: Mapped[str] = mapped_column(
        String(48), default="legacy_unversioned", server_default="legacy_unversioned"
    )
    view: Mapped[str] = mapped_column(String(16), index=True)  # ttm_live | closed_year
    # B3 economic taxonomy (ADR 0024). ``setor`` is always present (B3 snapshot or
    # the CVM single-level fallback); ``subsetor``/``segmento`` are NULL under the
    # fallback. Replaces the old five-value ``sector`` column.
    setor: Mapped[str] = mapped_column(String(64), index=True)
    subsetor: Mapped[str | None] = mapped_column(String(64))
    segmento: Mapped[str | None] = mapped_column(String(64))
    filed_regime: Mapped[str | None] = mapped_column(String(16))
    regime_source: Mapped[str | None] = mapped_column(String(24))
    issuer_name: Mapped[str | None] = mapped_column(String(256))
    issuer_cd_cvm: Mapped[str | None] = mapped_column(String(16))
    issuer_cnpj: Mapped[str | None] = mapped_column(String(32))
    debt_evidence_snapshot: Mapped[str | None] = mapped_column(String(16))
    debt_evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    reference_date: Mapped[date] = mapped_column(Date)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    price: Mapped[Decimal | None] = mapped_column(Numeric)
    price_source_code: Mapped[str | None] = mapped_column(String(12))
    price_source_session: Mapped[date | None] = mapped_column(Date)
    price_as_traded: Mapped[Decimal | None] = mapped_column(Numeric)
    price_adjusted: Mapped[Decimal | None] = mapped_column(Numeric)
    price_basis: Mapped[str | None] = mapped_column(String(24))
    share_count_basis: Mapped[str | None] = mapped_column(String(48))
    liquidity_basis: Mapped[str | None] = mapped_column(String(48))
    debt_basis: Mapped[str | None] = mapped_column(String(48))
    roic_tax_basis: Mapped[str | None] = mapped_column(String(32))

    roe: Mapped[Decimal | None] = mapped_column(Numeric)
    roe_total: Mapped[Decimal | None] = mapped_column(Numeric)
    roa: Mapped[Decimal | None] = mapped_column(Numeric)
    roa_total: Mapped[Decimal | None] = mapped_column(Numeric)
    roic_statutory: Mapped[Decimal | None] = mapped_column(Numeric)
    net_margin: Mapped[Decimal | None] = mapped_column(Numeric)
    net_margin_total: Mapped[Decimal | None] = mapped_column(Numeric)
    gross_margin: Mapped[Decimal | None] = mapped_column(Numeric)
    ebit_margin: Mapped[Decimal | None] = mapped_column(Numeric)
    ebitda_margin: Mapped[Decimal | None] = mapped_column(Numeric)
    asset_turnover: Mapped[Decimal | None] = mapped_column(Numeric)
    eps: Mapped[Decimal | None] = mapped_column(Numeric)
    eps_basic: Mapped[Decimal | None] = mapped_column(Numeric)
    eps_diluted: Mapped[Decimal | None] = mapped_column(Numeric)
    eps_basic_market: Mapped[Decimal | None] = mapped_column(Numeric)
    bvps: Mapped[Decimal | None] = mapped_column(Numeric)
    net_debt: Mapped[Decimal | None] = mapped_column(Numeric)
    cash_equivalents: Mapped[Decimal | None] = mapped_column(Numeric)
    current_financial_investments: Mapped[Decimal | None] = mapped_column(Numeric)
    net_debt_to_ebitda: Mapped[Decimal | None] = mapped_column(Numeric)
    net_debt_to_ebit: Mapped[Decimal | None] = mapped_column(Numeric)
    net_debt_to_equity: Mapped[Decimal | None] = mapped_column(Numeric)
    debt_to_equity: Mapped[Decimal | None] = mapped_column(Numeric)
    liabilities_to_assets: Mapped[Decimal | None] = mapped_column(Numeric)
    equity_to_assets: Mapped[Decimal | None] = mapped_column(Numeric)
    current_ratio: Mapped[Decimal | None] = mapped_column(Numeric)
    price_to_cfo: Mapped[Decimal | None] = mapped_column(Numeric)
    ev_cfo: Mapped[Decimal | None] = mapped_column(Numeric)
    ev_fcf: Mapped[Decimal | None] = mapped_column(Numeric)
    cash_ratio: Mapped[Decimal | None] = mapped_column(Numeric)
    quick_ratio: Mapped[Decimal | None] = mapped_column(Numeric)
    ev_revenue: Mapped[Decimal | None] = mapped_column(Numeric)
    governance: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    tag_along: Mapped[Decimal | None] = mapped_column(Numeric)
    free_float: Mapped[Decimal | None] = mapped_column(Numeric)
    price_to_ebitda: Mapped[Decimal | None] = mapped_column(Numeric)
    cfo_yield: Mapped[Decimal | None] = mapped_column(Numeric)
    cfo_margin: Mapped[Decimal | None] = mapped_column(Numeric)
    fcf_margin: Mapped[Decimal | None] = mapped_column(Numeric)
    cash_conversion: Mapped[Decimal | None] = mapped_column(Numeric)
    capex_to_cfo: Mapped[Decimal | None] = mapped_column(Numeric)
    revenue_growth: Mapped[Decimal | None] = mapped_column(Numeric)
    net_income_growth: Mapped[Decimal | None] = mapped_column(Numeric)
    revenue_cagr_5y: Mapped[Decimal | None] = mapped_column(Numeric)
    ebitda_cagr_5y: Mapped[Decimal | None] = mapped_column(Numeric)
    ebit_cagr_5y: Mapped[Decimal | None] = mapped_column(Numeric)
    net_income_cagr_5y: Mapped[Decimal | None] = mapped_column(Numeric)
    earnings_yield: Mapped[Decimal | None] = mapped_column(Numeric)
    pe_basic: Mapped[Decimal | None] = mapped_column(Numeric)
    pe_diluted: Mapped[Decimal | None] = mapped_column(Numeric)
    pb: Mapped[Decimal | None] = mapped_column(Numeric)
    company_pe: Mapped[Decimal | None] = mapped_column(Numeric)
    company_pb: Mapped[Decimal | None] = mapped_column(Numeric)
    pe_basic_market: Mapped[Decimal | None] = mapped_column(Numeric)
    psr: Mapped[Decimal | None] = mapped_column(Numeric)
    price_to_assets: Mapped[Decimal | None] = mapped_column(Numeric)
    price_to_ebit: Mapped[Decimal | None] = mapped_column(Numeric)
    price_to_working_capital: Mapped[Decimal | None] = mapped_column(Numeric)
    dividend_yield: Mapped[Decimal | None] = mapped_column(Numeric)
    payout_cash_paid_in_period: Mapped[Decimal | None] = mapped_column(Numeric)
    payout_declared_in_period: Mapped[Decimal | None] = mapped_column(Numeric)
    company_cash_yield_paid_in_period: Mapped[Decimal | None] = mapped_column(Numeric)
    company_yield_declared_in_period: Mapped[Decimal | None] = mapped_column(Numeric)
    ev_ebitda: Mapped[Decimal | None] = mapped_column(Numeric)
    ev_ebit: Mapped[Decimal | None] = mapped_column(Numeric)
    fcf: Mapped[Decimal | None] = mapped_column(Numeric)
    price_to_fcf: Mapped[Decimal | None] = mapped_column(Numeric)
    fcf_yield: Mapped[Decimal | None] = mapped_column(Numeric)
    revenue: Mapped[Decimal | None] = mapped_column(Numeric)
    costs: Mapped[Decimal | None] = mapped_column(Numeric)
    net_income: Mapped[Decimal | None] = mapped_column(Numeric)
    net_income_total: Mapped[Decimal | None] = mapped_column(Numeric)
    distributions_per_security: Mapped[Decimal | None] = mapped_column(Numeric)
    company_distributions_paid_in_period: Mapped[Decimal | None] = mapped_column(
        Numeric
    )
    company_distributions_declared_in_period: Mapped[Decimal | None] = mapped_column(
        Numeric
    )
    total_assets: Mapped[Decimal | None] = mapped_column(Numeric)
    total_liabilities: Mapped[Decimal | None] = mapped_column(Numeric)
    current_assets: Mapped[Decimal | None] = mapped_column(Numeric)
    noncurrent_assets: Mapped[Decimal | None] = mapped_column(Numeric)
    current_liabilities: Mapped[Decimal | None] = mapped_column(Numeric)
    noncurrent_liabilities: Mapped[Decimal | None] = mapped_column(Numeric)
    equity: Mapped[Decimal | None] = mapped_column(Numeric)
    equity_total: Mapped[Decimal | None] = mapped_column(Numeric)
    market_cap: Mapped[Decimal | None] = mapped_column(Numeric)
    enterprise_value: Mapped[Decimal | None] = mapped_column(Numeric)
    non_controlling_interests: Mapped[Decimal | None] = mapped_column(Numeric)
    shares: Mapped[Decimal | None] = mapped_column(Numeric)
    # Cause per null indicator, keyed by column name (#30's NullReason values).
    # NULL on rows computed before the vocabulary existed.
    null_reasons: Mapped[dict[str, str] | None] = mapped_column(JSON)
    # Raw-account provenance for the calculation roots (#260). Legacy rows keep
    # NULL until ``smaug analyze`` recomputes them.
    source_account_evidence: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    # Selected-period CPC 41 denominator lineage for a TTM window. Legacy rows
    # remain NULL until a subsequent ``smaug analyze`` run rebuilds the window.
    cpc41_window_provenance: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # Contract metadata for any published bank-regulatory ratio (#261).
    # FCA security-class identity and class-by-class cap ledger (#259). Legacy
    # rows remain readable with NULL and are backfilled by the next analyze run.
    share_class_mappings: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    class_market_values: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)
    capital_provenance: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    income_statement: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    cash_flow_statement: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON)

    __table_args__ = (
        Index(
            "uq_ticker_analysis_current_ttm",
            "ticker",
            unique=True,
            postgresql_where=text("view = 'ttm_live'"),
        ),
        Index(
            "uq_ticker_analysis_current_year",
            "ticker",
            "reference_date",
            unique=True,
            postgresql_where=text("view = 'closed_year'"),
        ),
    )


class UiDataRevisionRow(Base):
    """Generation advanced transactionally by changes to displayed SQL data."""

    __tablename__ = "ui_data_revision"
    __table_args__ = (CheckConstraint("id = 1", name="ck_ui_data_revision_singleton"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    generation: Mapped[int] = mapped_column(BigInteger)


class AnalysisOutcomeRow(Base):
    """Durable ticker/run status, separate from computed analysis cells."""

    __tablename__ = "analysis_outcomes"
    __table_args__ = (
        CheckConstraint(
            "status IN ('analyzed', 'skipped', 'error')",
            name="ck_analysis_outcomes_status",
        ),
        Index(
            "ix_analysis_outcomes_ticker_recorded_at",
            "ticker",
            "recorded_at",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), index=True)
    ticker: Mapped[str] = mapped_column(String(12), index=True)
    status: Mapped[str] = mapped_column(String(16))
    no_analysis_reason: Mapped[str | None] = mapped_column(String(64))
    detail: Mapped[str] = mapped_column(Text)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PriceHistoryRow(Base):
    """Append-only daily series; one atomic snapshot per CLI calculation."""

    __tablename__ = "price_histories"
    __table_args__ = (Index("ix_price_histories_latest", "ticker", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    ticker: Mapped[str] = mapped_column(String(12))
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    start_year: Mapped[int]
    end_year: Mapped[int]
    contract_version: Mapped[str] = mapped_column(String(48))
    price_basis: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(32))
    points: Mapped[list[dict[str, str]]] = mapped_column(JSON)
    gaps: Mapped[list[dict[str, str | int]]] = mapped_column(JSON)


class PriceRefreshRow(Base):
    """Singleton status for the automatic price refresh worker."""

    __tablename__ = "price_refresh_status"
    stage: Mapped[str | None] = mapped_column(String(40))
    progress_current: Mapped[int | None] = mapped_column(BigInteger())
    progress_total: Mapped[int | None] = mapped_column(BigInteger())
    progress_unit: Mapped[str | None] = mapped_column(String(16))
    stage_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    progress_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    last_successful_revision: Mapped[str | None] = mapped_column(String(64))

    id: Mapped[int] = mapped_column(primary_key=True)
    state: Mapped[Literal["idle", "running", "completed", "failed"]] = mapped_column(
        String(16)
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_count: Mapped[int | None]
    unchanged_count: Mapped[int | None]
    issues: Mapped[list[dict[str, str]] | None] = mapped_column(JSON)


class RefreshCheckpointRow(Base):
    """The MongoDB inputs represented by the last committed background update."""

    __tablename__ = "refresh_checkpoint"
    section_sources: Mapped[dict[str, str | None] | None] = mapped_column(JSON)
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_refresh_checkpoint_singleton"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    raw_id: Mapped[str | None] = mapped_column(String(24))
    archives: Mapped[dict[str, str]] = mapped_column(JSON)
    retry_tickers: Mapped[list[str]] = mapped_column(JSON, server_default="[]")
