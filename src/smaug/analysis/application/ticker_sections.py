"""Prepare published sections from the selected analysis and source mirror."""

from collections.abc import Callable, Sequence

from smaug.analysis.domain.entities import TickerAnalysis
from smaug.analysis.domain.incremental import SectionRefreshScope
from smaug.analysis.domain.ticker_sections import (
    DividendHistory,
    DividendHistoryReader,
    SectionAnalysisReader,
    ShareholdingReader,
    ShareholdingSection,
    TickerSectionRepository,
)
from smaug.portfolio.domain.share_classes import (
    EconomicRightsStatus,
    ShareClassMappingStatus,
)


class PublishTickerSections:
    def __init__(
        self,
        analyses: SectionAnalysisReader,
        source: Callable[[TickerAnalysis], DividendHistoryReader],
        dividends: TickerSectionRepository[DividendHistory],
        shareholder_source: Callable[[TickerAnalysis], ShareholdingReader],
        shareholders: TickerSectionRepository[ShareholdingSection],
    ) -> None:
        self._analyses = analyses
        self._source = source
        self._dividends = dividends
        self._shareholder_source = shareholder_source
        self._shareholders = shareholders

    async def execute(
        self,
        tickers: Sequence[str] | None = None,
        *,
        scope: SectionRefreshScope | None = None,
        missing_only: bool = False,
    ) -> int:
        """Publish the selected ticker sections and count changed results."""
        updated = 0
        for analysis in await self._analyses.section_analyses(tickers):
            ticker = analysis.ticker
            if scope is not None and not scope.includes(ticker, analysis.cd_cvm):
                continue
            if not missing_only or await self._dividends.get(ticker) is None:
                updated += await self._dividends.save(
                    ticker, await self._prepare_dividends(analysis)
                )
            if not missing_only or await self._shareholders.get(ticker) is None:
                updated += await self._shareholders.save(
                    ticker, await self._prepare_shareholders(analysis)
                )
        return updated

    async def _prepare_shareholders(
        self, analysis: TickerAnalysis
    ) -> ShareholdingSection:
        snapshot = await self._shareholder_source(analysis).latest(analysis.ticker)
        if snapshot is not None:
            return ShareholdingSection("available", None, snapshot, analysis.cd_cvm)
        return ShareholdingSection(
            "unavailable", "position_filing_missing_or_invalid", cd_cvm=analysis.cd_cvm
        )

    async def _prepare_dividends(self, analysis: TickerAnalysis) -> DividendHistory:
        share_class = _b3_cash_share_class(analysis)
        if share_class is None:
            return DividendHistory(
                "unresolved", "unresolved_share_class", cd_cvm=analysis.cd_cvm
            )
        payments, source = await self._source(analysis).history_for_class(
            analysis.ticker, share_class=share_class
        )
        if payments is None:
            return DividendHistory(
                "unavailable",
                "cash_distribution_coverage_unavailable",
                share_class=share_class,
                cd_cvm=analysis.cd_cvm,
                source=source,
            )
        return DividendHistory(
            "available" if payments else "empty",
            None,
            payments,
            share_class,
            analysis.cd_cvm,
            source,
        )


def _b3_cash_share_class(analysis: TickerAnalysis) -> str | None:
    matches = [
        mapping
        for mapping in analysis.share_class_mappings
        if mapping.symbol == analysis.ticker
        or any(item.symbol == analysis.ticker for item in mapping.code_evidence)
    ]
    if len(matches) != 1:
        return None
    mapping = matches[0]
    if (
        mapping.status is not ShareClassMappingStatus.RESOLVED
        or mapping.economic_rights is not EconomicRightsStatus.RESOLVED
        or mapping.per_share_class is None
    ):
        return None
    return mapping.per_share_class.value
