import { AlertCircle, CheckCircle2, Wrench } from "lucide-react";
import { useTranslation } from "react-i18next";

import i18n from "@/i18n";

import type { ChatToolTrace } from "./useNoteChat";

function shortJson(value: unknown): string {
  try {
    const text = JSON.stringify(value);
    return text.length > 180 ? `${text.slice(0, 177)}...` : text;
  } catch {
    return String(value);
  }
}

/** Runs when a tool result arrives (outside React), so it reads the shared
 *  i18n instance; the summary is stored on the trace as plain text. */
export function summarizeToolPayload(name: string, payload: unknown): string {
  if (!payload || typeof payload !== "object") return "";
  const t = i18n.t.bind(i18n);
  const obj = payload as Record<string, unknown>;
  if (typeof obj.error === "string") return obj.error;
  if (obj.kind === "note_edit_proposal") {
    if (obj.changed === false) {
      return typeof obj.reason === "string" && obj.reason
        ? obj.reason
        : t("discuss.trace.noChange");
    }
    return typeof obj.summary === "string" && obj.summary
      ? obj.summary
      : t("discuss.trace.proposalReady");
  }
  if (obj.kind === "note_edit_applied") {
    return typeof obj.summary === "string" && obj.summary
      ? obj.summary
      : t("discuss.trace.editApplied");
  }
  if (obj.kind === "note_edit_apply_rejected") {
    return typeof obj.error === "string" && obj.error
      ? obj.error
      : t("discuss.trace.applyRejected");
  }
  if (obj.kind === "draft_edit_proposal") {
    if (obj.changed === false) {
      return typeof obj.reason === "string" && obj.reason
        ? obj.reason
        : t("discuss.trace.draftNoChange");
    }
    return typeof obj.summary === "string" && obj.summary
      ? obj.summary
      : t("discuss.trace.draftDiffReady");
  }
  if (obj.kind === "draft_diff_accepted") return t("discuss.trace.draftDiffAccepted");
  if (obj.kind === "draft_diff_rejected") return t("discuss.trace.draftDiffRejected");
  if (obj.kind === "note_draft_committed") return t("discuss.trace.draftCommitted");
  if (Array.isArray(obj.findings) && typeof obj.summary === "string") {
    return t("discuss.trace.findings", {
      count: obj.findings.length,
      summary: obj.summary,
    });
  }
  if (Array.isArray(obj.results)) {
    const first = obj.results[0] as Record<string, unknown> | undefined;
    const title = typeof first?.title === "string" ? ` · ${first.title}` : "";
    return `${t("discuss.trace.results", { count: obj.results.length })}${title}`;
  }
  if (typeof obj.title === "string") return obj.title;
  if (typeof obj.content === "string") return obj.content.slice(0, 180);
  if (typeof obj.body === "string") return obj.body.slice(0, 180);
  return `${name}: ${shortJson(payload)}`;
}

export function ToolTrace({ trace }: { trace: ChatToolTrace }) {
  const { t } = useTranslation();
  const failed = trace.status === "error";
  const done = trace.status === "done";
  return (
    <div
      data-testid={`tool-trace-${trace.name}`}
      className="rounded-md border px-2.5 py-2 text-xs"
      style={{
        borderColor: "var(--line)",
        background: "var(--bg-1)",
        color: "var(--ink-mute)",
      }}
    >
      <div className="flex items-center gap-2">
        {failed ? (
          <AlertCircle className="size-3.5 text-red-600" />
        ) : done ? (
          <CheckCircle2 className="size-3.5 text-emerald-600" />
        ) : (
          <Wrench className="size-3.5" />
        )}
        <span className="font-mono uppercase tracking-wide">
          {trace.status === "calling"
            ? t("discuss.trace.statusCalling")
            : failed
              ? t("discuss.trace.statusFailed")
              : t("discuss.trace.statusDone")}
        </span>
        <span className="font-mono" style={{ color: "var(--ink)" }}>
          {trace.name}
        </span>
      </div>
      {Object.keys(trace.arguments ?? {}).length > 0 && (
        <div className="mt-1 break-words font-mono text-[10px]">
          {shortJson(trace.arguments)}
        </div>
      )}
      {trace.resultSummary && (
        <div className="mt-1 break-words" style={{ color: "var(--ink)" }}>
          {trace.resultSummary}
        </div>
      )}
    </div>
  );
}
