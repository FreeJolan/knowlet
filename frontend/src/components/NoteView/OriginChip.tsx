/**
 * ADR-0030 §3 — shows that an external AI agent wrote (or last revised)
 * this note and the user has not edited it since. Informational only:
 * the user's next edit to the title or body clears it on the backend.
 */

import { Bot } from "lucide-react";
import { useTranslation } from "react-i18next";

import type { NoteOrigin } from "@/api/types";

const AGENT_NAMES: Record<string, string> = {
  "claude-code": "Claude Code",
  codex: "Codex",
  antigravity: "Antigravity",
  cursor: "Cursor",
  "gemini-cli": "Gemini CLI",
};

export function agentDisplayName(agent: string | null | undefined): string | null {
  if (!agent) return null;
  return AGENT_NAMES[agent] ?? agent;
}

export function OriginChip({ origin }: { origin: NoteOrigin }): React.ReactElement {
  const { t } = useTranslation();
  const agent = agentDisplayName(origin.agent) ?? t("note.origin.unknownAgent");
  const label =
    origin.kind === "ai-drafted"
      ? t("note.origin.drafted", { agent })
      : t("note.origin.revised", { agent });
  return (
    <span
      className="inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px]"
      style={{
        borderColor: "var(--line)",
        background: "var(--bg-1)",
        color: "var(--ink-mute)",
      }}
      title={t("note.origin.hint")}
      data-testid="origin-chip"
      data-origin={origin.kind}
    >
      <Bot className="size-3.5" />
      <span>{label}</span>
    </span>
  );
}
