"use client";

import { useState } from "react";
import { FiChevronDown } from "react-icons/fi";
import type { RefreshStatus } from "@/lib/types";

const stages: Record<string, string> = {
  pending: "Aguardando atualização",
  downloading_mongo: "Baixando a base de dados",
  restoring_mongo: "Restaurando a base de dados",
  syncing_sources: "Sincronizando CVM e B3",
  calculating_indicators: "Calculando indicadores",
  publishing: "Publicando resultados",
  completed: "Atualização concluída",
};

const guidance: Record<string, string> = {
  downloading_mongo: "Verifique sua conexão e o espaço disponível para o download.",
  restoring_mongo: "Verifique o MongoDB e o espaço disponível no Docker.",
  syncing_sources: "Verifique o acesso à CVM e à B3.",
};

const dateTime = (value: string) => new Date(value).toLocaleString("pt-BR", {
  dateStyle: "short", timeStyle: "medium",
});

export function RefreshSummary({ status, offline }: { status: RefreshStatus; offline: boolean }) {
  const [expanded, setExpanded] = useState<boolean>();
  const failed = status.state === "failed";
  const stage = status.stage ?? status.state;
  const label = stages[stage] ?? "Atualização de dados";
  const open = expanded ?? (failed || (!status.completed_at && status.state !== "completed"));
  const { progress_current: current, progress_total: total } = status;
  const percent = current !== null && total !== null && total > 0
    ? (current / total).toLocaleString("pt-BR", { style: "percent", maximumFractionDigits: 1 })
    : null;
  const saved = status.completed_at
    ? "Última atualização em " + dateTime(status.completed_at)
    : status.last_successful_revision
      ? "Base inicial · revisão " + status.last_successful_revision.slice(0, 12)
      : null;
  if (!status.enabled && status.state === "idle") return null;
  const heading = offline ? "Acompanhamento indisponível"
    : failed ? "Atualização interrompida · " + label
    : status.state === "completed" && saved ? saved : label;

  return (
    <section className="panel mb-6 rounded-xl text-sm" aria-label="Atualização de dados">
      <button type="button" aria-label={heading} aria-expanded={open} aria-controls="refresh-details"
        className="flex w-full items-center gap-3 rounded-xl px-4 py-3 text-left focus-visible:outline-gold-500"
        onClick={() => setExpanded(!open)}>
        <span role="status" className={failed ? "text-ember-400" : "text-ink-100"}>{heading}</span>
        <span className="nums ml-auto text-gold-400">{!offline && percent}</span>
        <FiChevronDown aria-hidden className={open ? "rotate-180" : ""} />
      </button>
      <div id="refresh-details" hidden={!open} className="space-y-2 px-4 pb-4 text-ink-300">
        {offline && <p>Exibindo o último estado conhecido. Verifique se a API está disponível.</p>}
        {percent && current !== null && total !== null && (
          <>
            <progress className="block h-1 w-full accent-gold-500" aria-label={label} value={current} max={total} />
            <p className="nums">{current.toLocaleString("pt-BR")} de {total.toLocaleString("pt-BR")} {status.progress_unit === "bytes" ? "bytes" : "ativos"}</p>
          </>
        )}
        {failed && <p>{guidance[stage] ?? "Consulte os logs do serviço api no Docker."}</p>}
        {failed && status.enabled && status.retry_at && !offline &&
          <p>Nova tentativa prevista em <span className="nums">{dateTime(status.retry_at)}</span>.</p>}
        {status.issues.length > 0 && <p>Ocorrências em {status.issues.slice(0, 5).map(item => item.ticker).join(", ")}{status.issues.length > 5 && "…"}</p>}
        {saved && heading !== saved && <p className="nums">{saved}</p>}
        {status.state === "completed" ? <p>Atualização concluída.</p> : <p>Você pode continuar consultando os dados disponíveis.</p>}
      </div>
    </section>
  );
}
