import type { QueryClient } from "@tanstack/react-query";

/**
 * Flushing unsaved edits before the page loses its backend.
 *
 * A desktop vault switch stops the running backend before it starts the
 * next one (the next one reuses the port, which keeps this page's origin
 * and so its localStorage). Edits still waiting for a debounced autosave
 * would go to a stopped backend, so the switch first asks every open
 * editor to save now and waits until those writes have landed.
 *
 * Editors listen for `FLUSH_PENDING_EDITS_EVENT`, start their save, and
 * pass any write that is not a TanStack mutation to `detail.waitFor`.
 * Mutations are awaited through the query client.
 */

export const FLUSH_PENDING_EDITS_EVENT = "knowlet:flush-pending-edits";

export type FlushPendingEditsDetail = {
  waitFor: (write: Promise<unknown>) => void;
};

const POLL_MS = 50;

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms));
}

async function untilNoMutations(qc: QueryClient, deadline: number): Promise<void> {
  // mutate() registers its mutation after the current task.
  await sleep(0);
  while (qc.isMutating() > 0 && Date.now() < deadline) {
    await sleep(POLL_MS);
  }
}

/** Resolves once open editors have saved, or after `timeoutMs`. Never rejects. */
export async function flushPendingEdits(
  qc: QueryClient,
  timeoutMs: number,
): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  const writes: Promise<unknown>[] = [];
  const detail: FlushPendingEditsDetail = {
    waitFor: (write) => writes.push(write),
  };
  window.dispatchEvent(
    new CustomEvent<FlushPendingEditsDetail>(FLUSH_PENDING_EDITS_EVENT, { detail }),
  );
  await Promise.race([
    Promise.allSettled([...writes, untilNoMutations(qc, deadline)]),
    sleep(timeoutMs),
  ]);
}

export function onFlushPendingEdits(
  handler: (detail: FlushPendingEditsDetail) => void,
): () => void {
  const listener = (event: Event) => {
    handler((event as CustomEvent<FlushPendingEditsDetail>).detail);
  };
  window.addEventListener(FLUSH_PENDING_EDITS_EVENT, listener);
  return () => window.removeEventListener(FLUSH_PENDING_EDITS_EVENT, listener);
}
