"""Publish stage boundaries immediately and throttle intermediate counters."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from smaug.analysis.domain.price_refresh import PriceRefreshStatusRepository


class RefreshProgress:
    def __init__(self, repository: PriceRefreshStatusRepository) -> None:
        self._repository = repository
        self._last: datetime | None = None
        self._stage: str | None = None

    async def report(
        self,
        stage: str,
        current: int | None = None,
        total: int | None = None,
        unit: str | None = None,
    ) -> None:
        now = datetime.now(UTC)
        if (
            stage == self._stage
            and current != total
            and self._last
            and now - self._last < timedelta(seconds=2)
        ):
            return
        status = await self._repository.read()
        await self._repository.save(
            replace(
                status,
                stage=stage,
                progress_current=current,
                progress_total=total,
                progress_unit=unit,
                progress_updated_at=now,
                stage_started_at=status.stage_started_at
                if status.stage == stage
                else now,
            )
        )
        self._last = now
        self._stage = stage
