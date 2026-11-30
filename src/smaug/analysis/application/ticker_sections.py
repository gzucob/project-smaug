"""Prepare published sections from the selected analysis and source mirror."""

from collections.abc import Callable, Sequence

from smaug.analysis.domain.entities import TickerAnalysis
from smaug.analysis.domain.ticker_sections import (
    DividendHistory,
    DividendHistoryReader,
    SectionAnalysisReader,
    TickerSectionRepository,
)
from smaug.portfolio.domain.share_classes import (
    EconomicRightsStatus,
    ShareClassMappingStatus,
)


class PublishDividendHistories:
    def __init__(
        self,
        analyses: SectionAnalysisReader,
        source: Callable[[TickerAnalysis], DividendHistoryReader],
        store: TickerSectionRepository[DividendHistory],
    ) -> None:
        self._analyses = analyses
        self._source = source
        self._store = store

    async def execute(self, tickers: Sequence[str] | None = None) -> int:
        """Publish the sections for current analyses and count changed results."""
        updated = 0
        for analysis in await self._analyses.section_analyses(tickers):
            updated += await self._store.save(
                analysis.ticker, await self._prepare(analysis)
            )
        return updated

    async def _prepare(self, analysis: TickerAnalysis) -> DividendHistory:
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
