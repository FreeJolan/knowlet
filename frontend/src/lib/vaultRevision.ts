/**
 * ADR-0030 — refresh the UI when the vault changes behind its back.
 *
 * External agents write through the `knowlet` CLI in another process,
 * so nothing in this app hears about it. The backend exposes a cheap
 * revision token (newest audit-log event + drafts folder mtime); this
 * hook polls it while the window is visible, and right away when the
 * window regains focus, and invalidates vault-derived queries when it
 * moves. An open note reloads through NoteView's existing
 * external-change handling (unsaved input is kept, never overwritten).
 */

import { type QueryClient, useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

import { getVaultRevision } from "@/api/client";
import { QK } from "@/lib/queryClient";

export const VAULT_REVISION_POLL_MS = 3000;

const VAULT_QUERY_KEYS: readonly (readonly unknown[])[] = [
  QK.tree,
  QK.tags,
  QK.tagsWithNotes,
  QK.graph,
  QK.favorites,
  QK.trash,
  QK.templates,
  ["note"],
  ["backlinks"],
  ["tag-notes"],
  ["search"],
  ["drafts"],
];

export function invalidateVaultQueries(qc: QueryClient): void {
  for (const queryKey of VAULT_QUERY_KEYS) {
    void qc.invalidateQueries({ queryKey });
  }
}

export function useVaultRevisionWatcher(
  intervalMs: number = VAULT_REVISION_POLL_MS,
): void {
  const qc = useQueryClient();
  useEffect(() => {
    let last: string | null = null;
    let inFlight = false;
    let stopped = false;
    const check = async () => {
      if (inFlight || document.visibilityState !== "visible") return;
      inFlight = true;
      try {
        const { revision } = await getVaultRevision();
        if (stopped) return;
        // While this window's own writes are in flight, a refetch would
        // race their optimistic updates; their onSettled refreshes what
        // they touched, and anything else is picked up next tick.
        if (qc.isMutating() > 0) return;
        if (last !== null && revision !== last) invalidateVaultQueries(qc);
        last = revision;
      } catch {
        // Backend restarting / vault switching: try again next tick.
      } finally {
        inFlight = false;
      }
    };
    const onWake = () => void check();
    void check();
    const timer = window.setInterval(onWake, intervalMs);
    window.addEventListener("focus", onWake);
    document.addEventListener("visibilitychange", onWake);
    return () => {
      stopped = true;
      window.clearInterval(timer);
      window.removeEventListener("focus", onWake);
      document.removeEventListener("visibilitychange", onWake);
    };
  }, [qc, intervalMs]);
}
