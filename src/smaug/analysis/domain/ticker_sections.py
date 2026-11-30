"""Published ticker detail and the ports that prepare and store it."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal, Protocol

from smaug.analysis.domain.dividends import CashEvent
from smaug.analysis.domain.entities import TickerAnalysis


@dataclass(frozen=True, slots=True)
class DividendHistorySource:
    """B3 history, listing schedule and validation records used for selection."""

    cash_rows: tuple[str, ...] = ()
    listing_row: str | None = None
    validation: str | None = None


@dataclass(frozen=True, slots=True)
class DividendPayment:
    event: CashEvent
    payment_dates: tuple[date, ...]


@dataclass(frozen=True, slots=True)
class DividendHistory:
    coverage: Literal["available", "empty", "unavailable", "unresolved"]
    reason: str | None
    payments: tuple[DividendPayment, ...] = ()
    share_class: str | None = None
    cd_cvm: str | None = None
    source: DividendHistorySource = DividendHistorySource()


class DividendHistoryReader(Protocol):
    async def history_for_class(
        self, ticker: str, *, share_class: str
    ) -> tuple[tuple[DividendPayment, ...] | None, DividendHistorySource]: ...


class SectionAnalysisReader(Protocol):
    async def section_analyses(
        self, tickers: Sequence[str] | None
    ) -> list[TickerAnalysis]: ...


class TickerSectionRepository[Section](Protocol):
    async def get(self, ticker: str) -> Section | None: ...

    async def save(self, ticker: str, section: Section) -> bool: ...
