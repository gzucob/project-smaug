"""CLI presentation helpers (pure functions)."""

from datetime import UTC, date, datetime
from decimal import Decimal

from smaug.analysis.application.analyze import (
    AnalysisRun,
    AnalysisStatus,
    NoAnalysisReason,
    TickerOutcome,
)
from smaug.analysis.application.doctor import (
    DoctorReport,
    ExerciseCoverage,
    IndicatorCoverage,
    MarketAlternative,
    TickerCoverage,
)
from smaug.analysis.application.drift import AccountDrift, DriftReport, TickerDrift
from smaug.analysis.domain.entities import VIEW_CLOSED_YEAR, TickerAnalysis
from smaug.analysis.domain.financials import (
    AccountingRegime,
    Cpc41AccountEvidence,
    Cpc41EvidenceStatus,
    Cpc41PeriodProvenance,
    Cpc41SelectionStatus,
    Cpc41WindowProvenance,
    DebtBlocker,
    DebtCoverageEvidence,
    DebtEvidenceSnapshot,
    RegimeSource,
)
from smaug.analysis.domain.indicators import Indicators, NullReason
from smaug.analysis.domain.outcomes import AnalysisOutcome
from smaug.entrypoints.cli import (
    _class_mappings_resolver,
    _format_collection_log,
    _ticker_identity_error,
    format_analysis,
    format_analysis_run,
    format_doctor,
    format_doctor_summary,
    format_drift_summary,
    format_ingestion_metrics,
    format_ingestion_runs,
    format_ingestion_validations,
    format_report,
    format_share_class_identity_matrix,
)
from smaug.ingestion.application.ingest import FetchOutcome, OutcomeStatus
from smaug.ingestion.application.report import CompletenessReportUseCase
from smaug.ingestion.domain.runs import (
    IngestionRun,
    IngestionRunCounts,
    IngestionRunMetrics,
    IngestionRunParameters,
    IngestionRunStatus,
    ParserIdentity,
    TickerScope,
)
from smaug.ingestion.domain.validation import (
    BatchValidationStatus,
    IngestionValidationReport,
    SourceBatchValidation,
    ValidationFinding,
    ValidationRule,
)
from smaug.portfolio.domain.company import CompanyIdentity, InstrumentKind
from smaug.portfolio.domain.sectors import Sector
from smaug.portfolio.domain.share_classes import (
    PerShareClass,
    ShareClassMapping,
    ShareClassMappingReason,
    ShareClassMappingStatus,
    ShareKind,
    TickerCodeEvidence,
    UnitComponent,
)
from smaug.portfolio.domain.taxonomy import Classification
from smaug.shared.errors import IneligibleInstrumentError, UnknownTickerError
from tests.fakes import FakeRawIngestionRepository, fake_sector_resolver, make_snapshot


def test_cli_distinguishes_an_extinguished_security_from_an_unknown_ticker() -> None:
    ended = date(2022, 1, 3)
    identity = CompanyIdentity(
        ticker="OLDX3",
        cd_cvm="9512",
        cnpj="33.000.167/0001-01",
        denom="Companhia Exemplo",
        cvm_sector="Energia",
        situation="Ativo",
        instrument_kind=InstrumentKind.COMMON_SHARE,
        instrument_type="Ações ordinárias",
        trading_ended=ended,
    )
    identities = {identity.ticker: identity}

    rejected = _ticker_identity_error("OLDX3", identities)
    assert isinstance(rejected, IneligibleInstrumentError)
    assert rejected.ticker == "OLDX3"
    assert rejected.reason == f"trading ended on {ended.isoformat()}"
    assert str(rejected) == "Ineligible instrument: OLDX3 (trading ended on 2022-01-03)"
    assert isinstance(
        _ticker_identity_error("MISSING3", identities), UnknownTickerError
    )


def test_should_render_collection_log_with_summary() -> None:
    outcomes = [
        FetchOutcome("PETR4", "financialData", OutcomeStatus.STORED, 200, "ok"),
        FetchOutcome("BBAS3", "financialData", OutcomeStatus.SKIPPED, 404, "nope"),
    ]

    log = _format_collection_log(outcomes)

    assert "Collection log" in log
    assert "stored=1" in log
    assert "skipped=1" in log


def test_class_mapping_resolver_preserves_b3_and_historical_fca_evidence() -> None:
    mapping = ShareClassMapping(
        class_id="12.000.000/0001-00:ON",
        symbol="MBRF3",
        kind=ShareKind.COMMON,
        per_share_class=PerShareClass.ORDINARY,
        resolution_reason=ShareClassMappingReason.B3_CODE_PRECEDENCE,
        code_evidence=(TickerCodeEvidence("MBRF3", source="b3_get_detail"),),
        evidence=("cvm_fca.placeholder", "b3.get_detail", "b3.cotahist"),
    )
    identity = CompanyIdentity(
        ticker="MBRF3",
        cd_cvm="123",
        cnpj="12.000.000/0001-00",
        denom="TEST S.A.",
        cvm_sector="Diversos",
        situation="Ativo",
        instrument_kind=InstrumentKind.COMMON_SHARE,
        instrument_type="Ações Ordinárias",
        share_class_mappings=(mapping,),
    )
    resolver = _class_mappings_resolver(
        {"MBRF3": identity},
        lambda _ticker: (TickerCodeEvidence("MBRF3", (2022, 2023)),),
    )

    resolved = resolver("MBRF3")[0]

    assert {(item.source, item.filed_years) for item in resolved.code_evidence} == {
        ("b3_get_detail", ()),
        ("cvm_fca", (2022, 2023)),
    }
    assert resolved.resolution_reason is ShareClassMappingReason.B3_CODE_PRECEDENCE


def test_share_class_identity_matrix_names_unit_components_and_decision() -> None:
    cnpj = "30.306.294/0001-45"
    mapping = ShareClassMapping(
        class_id=f"{cnpj}:ON",
        symbol=None,
        kind=ShareKind.COMMON,
        per_share_class=PerShareClass.ORDINARY,
        status=ShareClassMappingStatus.UNRESOLVED,
        resolution_reason=ShareClassMappingReason.MISSING_COMPONENT_CODE,
        evidence=("cvm_fca.ambiguous_share_class",),
    )
    identity = CompanyIdentity(
        ticker="ALUP11",
        cd_cvm="21490",
        cnpj=cnpj,
        denom="TEST S.A.",
        cvm_sector="Energia Elétrica",
        situation="Ativo",
        instrument_kind=InstrumentKind.UNIT,
        instrument_type="Units",
        unit_components=(UnitComponent(1, PerShareClass.ORDINARY),),
        share_class_mappings=(mapping,),
    )

    output = format_share_class_identity_matrix(("ALUP11",), {"ALUP11": identity})

    assert "ticker=ALUP11 cd_cvm=21490" in output
    assert "components=1xON:<missing>" in output
    assert "status=unresolved symbol=- reason=missing_component_code" in output


def test_should_render_persisted_run_provenance_and_incomplete_marker() -> None:
    run = IngestionRun(
        run_id="run-123",
        started_at=datetime(2026, 8, 6, 12, 0, tzinfo=UTC),
        ended_at=None,
        status=IngestionRunStatus.RUNNING,
        parameters=IngestionRunParameters(
            ticker_scope=TickerScope.ALL,
            tickers=("PETR4", "VALE3"),
            years=(2023, 2024),
            document="DFP",
            modules=("DRE", "BPA"),
            force=False,
            verbose=False,
        ),
        application_commit="abc123",
        parsers=(ParserIdentity("cvm.statements.csv", 1),),
        counts=IngestionRunCounts(planned=10, stored=3, unchanged=1, skipped=1),
    )

    output = format_ingestion_runs((run,))

    assert "run-123  running (incomplete)" in output
    assert "scope=all tickers=2 [PETR4, VALE3]" in output
    assert "document=DFP years=2023,2024" in output
    assert "commit=abc123" in output
    assert "cvm.statements.csv@1" in output
    assert "calls=5/10 excluded=0 remaining=5" in output
    assert "unchanged=1" in output


def test_ingestion_metrics_include_throughput_volume_and_cache_behavior() -> None:
    run = IngestionRun(
        run_id="run-123",
        started_at=datetime(2026, 8, 6, 12, 0, tzinfo=UTC),
        ended_at=datetime(2026, 8, 6, 12, 0, 2, tzinfo=UTC),
        status=IngestionRunStatus.COMPLETED,
        parameters=IngestionRunParameters(
            ticker_scope=TickerScope.EXPLICIT,
            tickers=("PETR4",),
            years=(2024,),
            document="DFP",
            modules=("DRE",),
            force=False,
            verbose=False,
            concurrency=8,
        ),
        application_commit="abc123",
        parsers=(),
        counts=IngestionRunCounts(planned=4, stored=4),
        metrics=IngestionRunMetrics(
            source_seconds=1.25,
            download_seconds=0.5,
            parse_seconds=1.0,
            store_seconds=0.25,
            payload_bytes=120,
            archive_bytes=1024,
            rows=4,
            cache_hits=3,
            cache_misses=1,
        ),
    )

    output = format_ingestion_metrics(run)

    assert "elapsed=2.000s" in output
    assert "throughput=2.00 calls/s" in output
    assert "rows=4" in output
    assert "archive_bytes=1024" in output
    assert "cache_hit=3 cache_miss=1" in output


def test_should_render_quarantine_evidence_and_reprocessing_guidance() -> None:
    report = IngestionValidationReport(
        report_id="validation-123",
        run_id="run-123",
        recorded_at=datetime(2026, 8, 10, tzinfo=UTC),
        status=BatchValidationStatus.QUARANTINED,
        validation=SourceBatchValidation(
            source="cvm",
            batch="dfp_cia_aberta_2024.zip",
            module="DRE",
            artifact_id="sha256:" + "a" * 64,
            parser=ParserIdentity("cvm.statements.csv", 1),
            rules=(ValidationRule("csv-schema", 1),),
            findings=(ValidationFinding("csv-schema", "DRE lacks VL_CONTA"),),
        ),
    )

    output = format_ingestion_validations((report,))

    assert "validation-123  quarantined run=run-123" in output
    assert "csv-schema@1" in output
    assert "DRE lacks VL_CONTA" in output
    assert "rerun the same ingest command with --force" in output


def test_should_render_cash_row_reconciliation_without_dumping_raw_evidence() -> None:
    report = IngestionValidationReport(
        report_id="validation-cash",
        run_id="run-123",
        recorded_at=datetime(2026, 8, 10, tzinfo=UTC),
        status=BatchValidationStatus.ACCEPTED,
        validation=SourceBatchValidation(
            source="b3",
            batch="GetListedCashDividends:BBDC",
            module="CASH_DIVIDEND_B3",
            parser=ParserIdentity("b3.cash-dividends.json", 2),
            rules=(ValidationRule("row-reconciliation", 1),),
            observations={
                "rows": 4,
                "fetched": 4,
                "accepted": 2,
                "rejected": 1,
                "deduplicated": 1,
                "coverage_established": False,
            },
            evidence={"rejected_rows": [{"row": 4}], "deduplicated_rows": [{"row": 3}]},
        ),
    )

    output = format_ingestion_validations((report,))

    assert "reconciliation=fetched=4 accepted=2 rejected=1 deduplicated=1" in output
    assert "coverage_established=False" in output
    assert "evidence=rejected_rows count=1" in output
    assert "evidence=deduplicated_rows count=1" in output
    assert '"row": 4' not in output


def test_should_render_doctor_coverage_with_named_and_unclassified() -> None:
    report = DoctorReport(
        tickers=(
            TickerCoverage(
                ticker="BBAS3",
                sector=Sector.BANK,
                exercises=(
                    ExerciseCoverage(
                        view=VIEW_CLOSED_YEAR,
                        reference_date=date(2024, 12, 31),
                        indicators=(
                            IndicatorCoverage("roe", True, None),
                            IndicatorCoverage(
                                "pe_basic", False, NullReason.MISSING_PRICE
                            ),
                            IndicatorCoverage("net_margin", False, None),
                        ),
                        price_source_code="AZZA3",
                        price_source_session=date(2026, 8, 14),
                    ),
                ),
            ),
            TickerCoverage(ticker="TAEE11", sector=Sector.UTILITY, exercises=()),
        )
    )

    out = format_doctor(report)

    # A named null surfaces its cause; an unclassified null is flagged, never dropped.
    assert "missing_price" in out
    assert "net_margin" in out
    assert "unclassified" in out
    assert "missing_price=1" in out  # breakdown tallies the named cause
    assert "price_source=B3:AZZA3@2026-08-14" in out
    assert "(no persisted analysis)" in out  # a ticker with nothing is still reported


def test_doctor_formatters_render_market_alternative_basis_and_disjoint_counts() -> (
    None
):
    eps_market = MarketAlternative(
        indicator="eps_basic_market",
        has_value=True,
        basis="security_market_convention",
        provenance=("cvm",),
    )
    pe_market = MarketAlternative(
        indicator="pe_basic_market",
        has_value=True,
        basis="security_market_convention",
        provenance=("cvm", "b3"),
    )
    strict_reasons = NullReason.MISSING_CPC41_DISCLOSURE
    with_alternative = _coverage(
        "AAAA3",
        IndicatorCoverage("eps", False, strict_reasons, eps_market),
        IndicatorCoverage("eps_basic", False, strict_reasons, eps_market),
        IndicatorCoverage("eps_diluted", False, strict_reasons),
        IndicatorCoverage("pe_basic", False, strict_reasons, pe_market),
        IndicatorCoverage("pe_diluted", False, strict_reasons),
    )
    without_alternative = _coverage(
        "BBBB3",
        IndicatorCoverage("eps", False, strict_reasons),
        IndicatorCoverage("eps_basic", False, strict_reasons),
        IndicatorCoverage("eps_diluted", False, strict_reasons),
        IndicatorCoverage("pe_basic", False, strict_reasons),
        IndicatorCoverage("pe_diluted", False, strict_reasons),
    )
    legitimate = _coverage(
        "CCCC3",
        IndicatorCoverage("eps", True, None),
        IndicatorCoverage("eps_basic", True, None),
        IndicatorCoverage("eps_diluted", True, None),
        IndicatorCoverage("pe_basic", False, NullReason.ZERO_DENOMINATOR),
        IndicatorCoverage("pe_diluted", True, None),
    )
    report = DoctorReport(tickers=(with_alternative, without_alternative, legitimate))

    verbose = format_doctor(report)
    summary = format_doctor_summary(report)
    expected_groups = (
        "strict CPC 41 null fields: with_market_alternative=3 "
        "without_market_alternative=7 legitimate_mathematical_or_historical=1 "
        "total=11"
    )
    for output in (verbose, summary):
        assert expected_groups in output
        assert (
            "basic EPS blocker rows (deduplicated; eps is an alias of eps_basic)"
            in output
        )
        assert "total=2 with_any_market_alternative=1 (50.0%)" in output
        assert "without_market_alternative=1 (50.0%)" in output
        assert (
            "alternative=eps_basic_market rows=1 (50.0% of basic EPS blocker rows) "
            "fields=2 basis=security_market_convention provenance=cvm"
        ) in output
        assert (
            "alternative=pe_basic_market rows=1 (50.0% of basic EPS blocker rows) "
            "fields=1 basis=security_market_convention provenance=cvm,b3"
        ) in output
    assert (
        "eps_basic                  missing_cpc41_disclosure | "
        "alternative=eps_basic_market status=available "
        "basis=security_market_convention provenance=cvm"
    ) in verbose


def test_should_render_expected_cpc41_refs_and_basis_statuses() -> None:
    provenance = Cpc41WindowProvenance(
        selected_periods=(
            Cpc41PeriodProvenance(
                reference_date=date(2024, 12, 31),
                disclosure_status=Cpc41EvidenceStatus.AMBIGUOUS,
                class_status=Cpc41EvidenceStatus.AMBIGUOUS,
                multiplier_status=Cpc41EvidenceStatus.ABSENT,
                basic_disclosure_status=Cpc41EvidenceStatus.ABSENT,
                diluted_disclosure_status=Cpc41EvidenceStatus.AMBIGUOUS,
                basic_class_status=Cpc41EvidenceStatus.ABSENT,
                diluted_class_status=Cpc41EvidenceStatus.AMBIGUOUS,
                basic_multiplier_status=Cpc41EvidenceStatus.ABSENT,
                diluted_multiplier_status=Cpc41EvidenceStatus.AMBIGUOUS,
                source_accounts=(
                    Cpc41AccountEvidence(
                        module="DRE",
                        code="3.99.01.*",
                        name="class label required",
                        selection_status=Cpc41SelectionStatus.ABSENT,
                        basis="basic",
                        expected=True,
                    ),
                ),
            ),
        ),
        basic_blocker=NullReason.MISSING_CPC41_DISCLOSURE,
    )
    report = DoctorReport(
        tickers=(
            TickerCoverage(
                ticker="PETR4",
                sector=Sector.COMMODITY,
                exercises=(
                    ExerciseCoverage(
                        view=VIEW_CLOSED_YEAR,
                        reference_date=date(2024, 12, 31),
                        indicators=(),
                        cpc41_window_provenance=provenance,
                    ),
                ),
            ),
        )
    )

    out = format_doctor(report)

    assert "basic=absent/absent/absent/absent" in out
    assert "diluted=ambiguous/ambiguous/ambiguous/absent" in out
    assert "module=DRE code=3.99.01.*" in out
    assert "name='class label required'" in out
    assert "selection=absent expected=true" in out


def test_should_render_analysis_with_view_tag() -> None:
    analyses = [
        TickerAnalysis(
            ticker="PETR4",
            classification=Classification(
                "Petróleo, Gás e Biocombustíveis",
                "Petróleo, Gás e Biocombustíveis",
                "Exploração, Refino e Distribuição",
            ),
            reference_date=date(2024, 12, 31),
            computed_at=datetime(2026, 7, 8, tzinfo=UTC),
            indicators=Indicators(pe_basic=Decimal("11.4")),
            price=Decimal("38.20"),
            price_adjusted=Decimal("30.48"),
            price_basis="b3_year_end_close",
            view="closed_year",
        )
    ]

    text = format_analysis(analyses)

    assert "closed_year" in text
    assert "2024-12-31" in text
    assert "b3_year_end_close" in text


async def test_should_render_report_with_missing_marker() -> None:
    repo = FakeRawIngestionRepository()
    await repo.add(
        make_snapshot(
            "PETR4",
            "DRE",
            {"accounts": [{"code": "3.01", "name": "Receita de Venda de Bens"}]},
        )
    )
    report = await CompletenessReportUseCase(
        repo, ["DRE", "BPA"], sector_resolver=fake_sector_resolver
    ).execute(["PETR4"])

    text = format_report(report)

    assert "PETR4" in text
    assert "MISSING" in text
    # The anchor the DRE alone cannot answer: the balance sheet was not collected.
    assert "Ativo Total" in text


def _analysis() -> TickerAnalysis:
    return TickerAnalysis(
        ticker="AAAA3",
        classification=Classification("Bens Industriais", "Máquinas", "Motores"),
        reference_date=date(2024, 12, 31),
        computed_at=datetime(2026, 7, 30, tzinfo=UTC),
        indicators=Indicators(pe_basic=Decimal("11.4")),
        price=Decimal("10"),
        price_basis="b3_year_end_close",
        view="closed_year",
    )


def _coverage(ticker: str, *cells: IndicatorCoverage) -> TickerCoverage:
    return TickerCoverage(
        ticker=ticker,
        sector=Sector.INDUSTRY,
        exercises=(
            ExerciseCoverage(
                view=VIEW_CLOSED_YEAR,
                reference_date=date(2024, 12, 31),
                indicators=cells,
            ),
        ),
    )


def test_doctor_summary_counts_causes_but_still_names_an_unclassified_null() -> None:
    # At exchange scale the per-cell listing is unreadable, so it is summarized —
    # except for the one finding that asks for work, which is named per ticker.
    report = DoctorReport(
        tickers=(
            _coverage(
                "AAAA3",
                IndicatorCoverage("roe", True, None),
                IndicatorCoverage("pe_basic", False, NullReason.MISSING_PRICE),
            ),
            _coverage(
                "BBBB3",
                IndicatorCoverage("pe_basic", False, NullReason.MISSING_PRICE),
                IndicatorCoverage("net_margin", False, None),
            ),
            TickerCoverage(ticker="CCCC3", sector=Sector.INDUSTRY, exercises=()),
        )
    )

    out = format_doctor_summary(report)

    assert "missing_price" in out
    assert "2 of 3 ticker(s) analyzed" in out
    assert "value=1" in out
    assert "price provenance=0/2 exercises" in out
    assert "unclassified=1" in out
    assert "BBBB3" in out  # the ticker carrying it is named
    assert "AAAA3" not in out  # a fully named ticker is a number, not a line
    assert "no persisted analysis: CCCC3" in out
    assert "requested=3 persisted=2 no-analysis=1 stale=0 legacy=0" in out
    assert "cells: total=4 values=1 nulls=3" in out
    assert "missing_or_recoverable=2 (66.7% of nulls; 50.0% of all cells)" in out
    assert "lower_bound=" not in out
    assert "upper_bound=" not in out
    assert "mixed_comparability=" not in out


def test_doctor_summary_says_so_when_every_null_is_named() -> None:
    report = DoctorReport(
        tickers=(
            _coverage(
                "AAAA3",
                IndicatorCoverage("roe", True, None),
                IndicatorCoverage("pe_basic", False, NullReason.MISSING_PRICE),
            ),
        )
    )

    assert "every null carries a named cause." in format_doctor_summary(report)


def test_doctor_formatters_render_named_skip_outcome_outside_cell_counts() -> None:
    outcome = AnalysisOutcome(
        run_id="analysis-run-3",
        ticker="TAEE11",
        status=AnalysisStatus.SKIPPED,
        recorded_at=datetime(2026, 8, 28, 12, 0, tzinfo=UTC),
        no_analysis_reason=NoAnalysisReason.NO_FOUR_QUARTER_WINDOW,
        detail="the CVM mirror has no complete four-quarter TTM window",
    )
    report = DoctorReport(
        tickers=(
            TickerCoverage(
                ticker="TAEE11",
                sector=Sector.UTILITY,
                exercises=(),
                outcome=outcome,
            ),
        )
    )

    verbose = format_doctor(report)
    summary = format_doctor_summary(report)

    for output in (verbose, summary):
        assert "TAEE11" in output
        assert "reason=no_four_quarter_window" in output
        assert "detail=the CVM mirror has no complete four-quarter TTM window" in output
        assert "cells: total=0" in output
    assert "no-analysis outcome" in verbose
    assert "latest no-analysis outcomes" in summary


def test_doctor_formatters_do_not_report_a_skip_reason_after_analyzed_outcome() -> None:
    report = DoctorReport(
        tickers=(
            TickerCoverage(
                ticker="TAEE11",
                sector=Sector.UTILITY,
                exercises=(),
                outcome=AnalysisOutcome(
                    run_id="analysis-run-4",
                    ticker="TAEE11",
                    status=AnalysisStatus.ANALYZED,
                    recorded_at=datetime(2026, 8, 28, 12, 1, tzinfo=UTC),
                    detail="one view stored",
                ),
            ),
        )
    )

    output = f"{format_doctor(report)}\n{format_doctor_summary(report)}"

    assert "no_four_quarter_window" not in output
    assert "no-analysis outcome" not in output
    assert "no persisted analysis: TAEE11" in output


def test_doctor_reconciles_debt_decisions_with_dependent_indicator_cells() -> None:
    evidence = DebtCoverageEvidence(
        regime=AccountingRegime.CORPORATE,
        regime_source=RegimeSource.FILED,
        primary_blocker=DebtBlocker.INCOMPLETE_DEBT_COVERAGE,
        secondary_blockers=(DebtBlocker.MISSING_NON_CURRENT_AGGREGATE,),
    )
    report = DoctorReport(
        tickers=(
            TickerCoverage(
                ticker="AAAA3",
                sector=Sector.INDUSTRY,
                exercises=(
                    ExerciseCoverage(
                        view=VIEW_CLOSED_YEAR,
                        reference_date=date(2024, 12, 31),
                        indicators=(
                            IndicatorCoverage(
                                "net_debt",
                                False,
                                NullReason.INCOMPLETE_DEBT_COVERAGE,
                            ),
                        ),
                        debt_evidence=evidence,
                        debt_evidence_snapshot=DebtEvidenceSnapshot.HISTORICAL,
                    ),
                ),
            ),
        )
    )

    out = format_doctor_summary(report)

    assert "persisted decisions=1 incomplete=1" in out
    assert "dependent indicator cells with incomplete_debt_coverage=1" in out
    assert "legacy snapshots=0 unclassified blockers=0" in out
    assert "one debt decision per persisted row" in out


def test_analysis_run_summary_names_a_failure_and_counts_the_rest() -> None:
    run = AnalysisRun(
        outcomes=(
            TickerOutcome("AAAA3", AnalysisStatus.ANALYZED, (_analysis(),)),
            TickerOutcome(
                "BBBB3",
                AnalysisStatus.SKIPPED,
                (),
                "no CVM fundamentals are mirrored",
                NoAnalysisReason.NO_MIRRORED_FUNDAMENTALS,
            ),
            TickerOutcome("CCCC3", AnalysisStatus.ERROR, (), "ValueError: boom"),
        )
    )

    out = format_analysis_run(run)

    assert "!! CCCC3" in out
    assert "ValueError: boom" in out
    assert "skipped:" in out
    assert "BBBB3    no_mirrored_fundamentals: no CVM fundamentals are mirrored" in out
    assert "3 ticker(s), 1 view(s) stored" in out
    assert "analyzed=1" in out


def _drift(ticker: str, account: str, read: tuple[int, ...], missing: tuple[int, ...]):
    return TickerDrift(
        ticker=ticker,
        years=tuple(sorted(read + missing)),
        accounts=(
            AccountDrift(account=account, read=read, missing=missing, boundaries=1),
        ),
    )


def test_drift_summary_rolls_up_per_account_with_the_urgent_side_first() -> None:
    # One filer's account drifting is a fact about that filer; the same account
    # drifting across many of them is one bug in our mapping.
    report = DriftReport(
        tickers=(
            _drift("AAAA3", "capex", read=(2021, 2022), missing=(2019, 2020)),
            _drift("BBBB3", "capex", read=(2021, 2022), missing=(2019, 2020)),
            _drift("CCCC3", "ebitda", read=(2019, 2020), missing=(2021, 2022)),
        )
    )

    out = format_drift_summary(report)

    # ebitda stopped mapping in the filings we read today, so it outranks capex,
    # which merely never reached the old chart.
    assert out.index("ebitda") < out.index("capex")
    assert "3 account/ticker pairs changed status across 2 account(s)" in out


def test_drift_summary_says_so_when_nothing_drifted() -> None:
    out = format_drift_summary(DriftReport(tickers=()))

    assert "no account changed status" in out
