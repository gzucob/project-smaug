"""Domain events published by the ingestion context."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from smaug.shared.events import DomainEvent


@dataclass(frozen=True)
class RawIngestionStored(DomainEvent):
    """A raw snapshot was persisted."""

    ticker: str
    module: str
    fetched_at: datetime
    http_status: int
