/**
 * Settings → Agents (ADR-0030 §5): install the `knowlet` command and
 * the knowlet Skill so external AI agents (Claude Code, Codex,
 * Antigravity…) can read and write this vault through the CLI.
 *
 * CLI mirror: `knowlet agent status | install | install-cli`.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Check, CheckCircle2, Copy, Loader2 } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import {
  type AgentAccessStatus,
  type AgentSkillTarget,
  getAgentAccess,
  getAgentCliPath,
  installAgentCli,
  installAgentSkill,
  uninstallAgentCli,
  uninstallAgentSkill,
} from "@/api/client";
import { apiErrorDetail } from "@/lib/apiError";
import { QK } from "@/lib/queryClient";

const PATH_FIX = `echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc`;

const buttonClass =
  "inline-flex shrink-0 items-center gap-1.5 rounded-full border px-3 py-1 text-xs transition-colors hover:bg-accent/30 disabled:opacity-50";

const primaryButtonStyle: React.CSSProperties = {
  background: "var(--accent-soft, rgba(91, 122, 156, 0.18))",
  color: "var(--accent-2, #34495e)",
  borderColor: "var(--accent, #5b7a9c)",
  fontWeight: 500,
};

function SectionTitle({ children }: { children: React.ReactNode }) {
  return (
    <div
      className="mb-2 font-mono text-[10.5px] uppercase tracking-wider"
      style={{ color: "var(--ink-mute)" }}
    >
      {children}
    </div>
  );
}

function CopyLine({ text, testId }: { text: string; testId: string }) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      setCopied(false);
    }
  };
  return (
    <div
      className="flex w-full items-center gap-2 rounded-md border px-2.5 py-1.5"
      style={{ borderColor: "var(--line)", background: "var(--bg-1)" }}
    >
      <code className="min-w-0 flex-1 break-all font-mono text-xs" data-testid={testId}>
        {text}
      </code>
      <button
        type="button"
        onClick={() => void copy()}
        className="inline-flex shrink-0 items-center gap-1 text-xs"
        style={{ color: "var(--ink-mute)" }}
        aria-label={t("agentAccess.copy")}
      >
        {copied ? <Check className="size-3.5" /> : <Copy className="size-3.5" />}
        {copied ? t("agentAccess.copied") : t("agentAccess.copy")}
      </button>
    </div>
  );
}

function Warning({ children, testId }: { children: React.ReactNode; testId: string }) {
  return (
    <div className="flex w-full items-start gap-1.5 text-xs" data-testid={testId}>
      <AlertTriangle
        className="mt-0.5 size-3.5 shrink-0"
        style={{ color: "var(--warn, #b7791f)" }}
      />
      <div className="min-w-0 flex-1">{children}</div>
    </div>
  );
}

function skillState(
  target: AgentSkillTarget,
): "foreign" | "installed" | "outdated" | "notInstalled" | "notDetected" {
  if (target.installed && !target.managed) return "foreign";
  if (target.installed) return target.up_to_date ? "installed" : "outdated";
  return target.detected ? "notInstalled" : "notDetected";
}

export function AgentAccessPanel(): React.ReactNode {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const q = useQuery<AgentAccessStatus>({
    queryKey: QK.agentAccess,
    queryFn: getAgentAccess,
    staleTime: 0,
  });
  const [error, setError] = useState<string | null>(null);
  const act = useMutation({
    mutationFn: (fn: () => Promise<AgentAccessStatus>) => fn(),
    onMutate: () => setError(null),
    onSuccess: (data) => {
      qc.setQueryData(QK.agentAccess, data);
      void qc.invalidateQueries({ queryKey: QK.agentCliPath });
    },
    onError: (e) => setError(apiErrorDetail(e, String(e))),
  });

  const data = q.data;
  const cli = data?.cli;
  const ours = Boolean(cli?.installed && cli.managed);
  // Only worth the login-shell round trip once our command is installed.
  const pathQ = useQuery({
    queryKey: QK.agentCliPath,
    queryFn: getAgentCliPath,
    staleTime: 0,
    enabled: ours,
  });
  const path = ours ? pathQ.data : undefined;
  const anySkill = data?.skill_targets.some((s) => s.installed && s.managed) ?? false;

  return (
    <div className="flex flex-col gap-6" data-testid="agent-access-panel">
      <div>
        <SectionTitle>{t("agentAccess.title")}</SectionTitle>
        <div className="text-muted-foreground text-xs">{t("agentAccess.blurb")}</div>
      </div>

      {q.isLoading && <Loader2 className="size-4 animate-spin" />}
      {q.isError && (
        <div className="text-destructive text-xs">
          {t("agentAccess.failed", { detail: apiErrorDetail(q.error, String(q.error)) })}
        </div>
      )}

      {cli && (
        <div>
          <SectionTitle>{t("agentAccess.cli.label")}</SectionTitle>
          <div className="flex flex-col gap-2">
            {!cli.available ? (
              <div className="text-muted-foreground text-xs" data-testid="agent-cli-desktop-only">
                {t("agentAccess.cli.desktopOnly")}
              </div>
            ) : (
              <div className="flex w-full items-center justify-between gap-3">
                <div className="flex min-w-0 items-center gap-2 text-xs" data-testid="agent-cli-state">
                  {cli.installed && cli.managed ? (
                    <>
                      <CheckCircle2 className="size-4 shrink-0 text-emerald-600 dark:text-emerald-400" />
                      <span className="break-all">
                        {t("agentAccess.cli.installed", { path: cli.path })}
                      </span>
                    </>
                  ) : cli.installed ? (
                    <span>{t("agentAccess.cli.foreign", { path: cli.path })}</span>
                  ) : (
                    <span>{t("agentAccess.cli.notInstalled")}</span>
                  )}
                </div>
                <div className="flex shrink-0 gap-2">
                  {cli.installed && cli.managed ? (
                    <>
                      {!cli.points_to_current && (
                        <button
                          type="button"
                          className={buttonClass}
                          style={primaryButtonStyle}
                          disabled={act.isPending}
                          onClick={() => act.mutate(installAgentCli)}
                          data-testid="agent-cli-install"
                        >
                          {t("agentAccess.cli.reinstall")}
                        </button>
                      )}
                      <button
                        type="button"
                        className={buttonClass}
                        style={{ borderColor: "var(--line)" }}
                        disabled={act.isPending}
                        onClick={() => act.mutate(uninstallAgentCli)}
                        data-testid="agent-cli-uninstall"
                      >
                        {t("agentAccess.cli.uninstall")}
                      </button>
                    </>
                  ) : (
                    !cli.installed && (
                      <button
                        type="button"
                        className={buttonClass}
                        style={primaryButtonStyle}
                        disabled={act.isPending}
                        onClick={() => act.mutate(installAgentCli)}
                        data-testid="agent-cli-install"
                      >
                        {t("agentAccess.cli.install")}
                      </button>
                    )
                  )}
                </div>
              </div>
            )}
            {cli.installed && cli.managed && !cli.points_to_current && cli.available && (
              <Warning testId="agent-cli-outdated">{t("agentAccess.cli.outdated")}</Warning>
            )}
            {ours && path?.on_path === false && (
              <Warning testId="agent-cli-not-on-path">
                <div className="mb-1.5">
                  {t("agentAccess.cli.notOnPath", { dir: cli.bin_dir })}
                </div>
                <CopyLine text={PATH_FIX} testId="agent-cli-path-fix" />
              </Warning>
            )}
            {ours && path?.shadowed_by && (
              <Warning testId="agent-cli-shadowed">
                {t("agentAccess.cli.shadowed", { path: path.shadowed_by })}
              </Warning>
            )}
          </div>
        </div>
      )}

      {data && (
        <div>
          <SectionTitle>{t("agentAccess.skill.label")}</SectionTitle>
          <div className="flex flex-col">
            {data.skill_targets.map((target) => {
              const state = skillState(target);
              return (
                <div
                  key={target.id}
                  className="flex items-center justify-between gap-3 border-b py-2 last:border-b-0"
                  style={{ borderColor: "var(--line)" }}
                  data-testid={`agent-skill-${target.id}`}
                  data-state={state}
                >
                  <div className="min-w-0 text-xs">
                    <div className="font-medium" title={target.path}>
                      {target.label}
                    </div>
                    <div style={{ color: "var(--ink-mute)" }}>
                      {t(`agentAccess.skill.${state}`)}
                    </div>
                  </div>
                  <div className="flex shrink-0 gap-2">
                    {(state === "notInstalled" ||
                      state === "notDetected" ||
                      state === "outdated") && (
                      <button
                        type="button"
                        className={buttonClass}
                        style={primaryButtonStyle}
                        disabled={act.isPending}
                        onClick={() => act.mutate(() => installAgentSkill(target.id))}
                        data-testid={`agent-skill-install-${target.id}`}
                      >
                        {state === "outdated"
                          ? t("agentAccess.skill.update")
                          : t("agentAccess.skill.install")}
                      </button>
                    )}
                    {target.installed && target.managed && (
                      <button
                        type="button"
                        className={buttonClass}
                        style={{ borderColor: "var(--line)" }}
                        disabled={act.isPending}
                        onClick={() => act.mutate(() => uninstallAgentSkill(target.id))}
                        data-testid={`agent-skill-uninstall-${target.id}`}
                      >
                        {t("agentAccess.skill.uninstall")}
                      </button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}

      {error && (
        <div className="text-destructive text-xs" data-testid="agent-access-error">
          {t("agentAccess.failed", { detail: error })}
        </div>
      )}

      {cli?.installed && cli.managed && anySkill && (
        <div data-testid="agent-try-it">
          <SectionTitle>{t("agentAccess.tryIt.label")}</SectionTitle>
          <CopyLine text={t("agentAccess.tryIt.prompt")} testId="agent-try-it-prompt" />
        </div>
      )}
    </div>
  );
}
