"""Shared read-only refresh contract for CLI and HTTP clients."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from smaug.analysis.domain.outcomes import AnalysisStatus, NoAnalysisReason
from smaug.analysis.domain.price_refresh import PriceRefreshStatus, RefreshIssueReason


class PriceRefreshIssueResponse(BaseModel):
    ticker: str
    reason: RefreshIssueReason
    analysis_status: AnalysisStatus | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    no_analysis_reason: NoAnalysisReason | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    detail: str | None = Field(default=None, exclude_if=lambda v: v is None)


class PriceRefreshResponse(BaseModel):
    enabled: bool
    stage: str | None
    progress_current: int | None
    progress_total: int | None
    progress_unit: str | None
    stage_started_at: datetime | None
    progress_updated_at: datetime | None
    retry_at: datetime | None
    error_code: str | None
    last_successful_revision: str | None
    state: Literal["idle", "running", "completed", "failed"]
    started_at: datetime | None
    checked_at: datetime | None
    completed_at: datetime | None
    updated_count: int | None
    unchanged_count: int | None
    issues: list[PriceRefreshIssueResponse]


def to_response(status: PriceRefreshStatus, enabled: bool) -> PriceRefreshResponse:
    return PriceRefreshResponse(
        enabled=enabled,
        stage=status.stage,
        progress_current=status.progress_current,
        progress_total=status.progress_total,
        progress_unit=status.progress_unit,
        stage_started_at=status.stage_started_at,
        progress_updated_at=status.progress_updated_at,
        retry_at=status.retry_at,
        error_code=status.error_code,
        last_successful_revision=status.last_successful_revision,
        state=status.state,
        started_at=status.started_at,
        checked_at=status.checked_at,
        completed_at=status.completed_at,
        updated_count=status.updated_count,
        unchanged_count=status.unchanged_count,
        issues=[
            PriceRefreshIssueResponse(
                ticker=item.ticker,
                reason=item.reason,
                analysis_status=item.analysis_status,
                no_analysis_reason=item.no_analysis_reason,
                detail=item.detail,
            )
            for item in status.issues
        ],
    )


_STAGES = {
    "pending": "Aguardando atualização",
    "downloading_mongo": "Baixando a base de dados",
    "restoring_mongo": "Restaurando a base de dados",
    "syncing_sources": "Sincronizando CVM e B3",
    "calculating_indicators": "Calculando indicadores",
    "publishing": "Publicando resultados",
    "completed": "Atualização concluída",
}


def describe(status: PriceRefreshResponse) -> str:
    label = _STAGES.get(status.stage or status.state, "Aguardando atualização")
    if not status.enabled and status.state == "idle":
        label = "Atualizações automáticas desativadas"
    current, total = status.progress_current, status.progress_total
    if current is not None and total and total > 0:
        unit = "ativos" if status.progress_unit == "tickers" else "bytes"
        percent = f"{100 * current / total:.1f}".replace(".", ",")
        label += f" · {current} de {total} {unit} ({percent}%)"
    if status.state == "failed":
        hint = {
            "downloading_mongo": "Verifique a conexão e o espaço disponível.",
            "restoring_mongo": "Verifique o MongoDB e o espaço no Docker.",
            "syncing_sources": "Verifique o acesso à CVM e à B3.",
        }.get(status.stage or "", "Consulte os logs do serviço api no Docker.")
        label = f"Falha · {label}. {hint}"
        if status.enabled and status.retry_at:
            label += f" Nova tentativa prevista em {status.retry_at.isoformat()}."
    if status.completed_at:
        label += f" · Último sucesso em {status.completed_at.isoformat()}"
    elif status.last_successful_revision:
        label += f" · Revisão {status.last_successful_revision[:12]}"
    if status.issues:
        label += f" · {len(status.issues)} ocorrências (consulte --json)"
    return label
