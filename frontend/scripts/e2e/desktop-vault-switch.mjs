// E2E: a desktop vault switch saves pending edits before the shell stops
// the backend.
//
// The shell stops the running backend before starting the next vault's (so
// the next one can reuse the port, which keeps the page origin and its
// localStorage). It emits `knowlet-vault-switch-start` and waits for the
// page to call `desktop_vault_switch_ready`; by then every edit typed so far
// must be on disk, including one still waiting for the 800 ms autosave.

import { assert, exitAfter, runTest, setupTestEnv } from "./_fixture.mjs";

const env = await setupTestEnv({
  notes: [{ title: "alpha", body: "starting body" }],
  language: "en",
});
const { page, baseURL, teardown } = env;

await page.addInitScript(() => {
  const callbacks = new Map();
  const listeners = [];
  let nextId = 1;
  globalThis.isTauri = true;
  window.__KNOWLET_SWITCH__ = { readyCalls: [] };
  window.__fireTauriEvent = (event, payload) => {
    for (const listener of listeners) {
      if (listener.event === event) {
        callbacks.get(listener.handler)?.({ event, id: listener.id, payload });
      }
    }
  };
  window.__TAURI_INTERNALS__ = {
    invoke: async (cmd, args = {}) => {
      if (cmd === "plugin:event|listen") {
        const id = nextId++;
        listeners.push({ event: args.event, handler: args.handler, id });
        return id;
      }
      if (cmd === "desktop_vault_switch_ready") {
        // What the backend holds at the moment the shell may stop it.
        const notes = await (await fetch("/api/notes")).json();
        const alpha = notes.find((n) => n.title === "alpha");
        const full = await (await fetch(`/api/notes/${alpha.id}`)).json();
        window.__KNOWLET_SWITCH__.readyCalls.push({ body: full.body });
        return null;
      }
      return null;
    },
    transformCallback: (callback) => {
      const id = nextId++;
      callbacks.set(id, callback);
      return id;
    },
    unregisterCallback: (id) => callbacks.delete(id),
    runCallback: () => {},
    callbacks,
    convertFileSrc: (filePath) => filePath,
  };
});

async function readyCalls() {
  return page.evaluate(() => window.__KNOWLET_SWITCH__.readyCalls);
}

try {
  await page.goto(baseURL, { waitUntil: "networkidle" });
  await page.waitForTimeout(500);

  await runTest("a switch with nothing pending reports ready right away", async () => {
    const started = Date.now();
    await page.evaluate(() =>
      window.__fireTauriEvent("knowlet-vault-switch-start", {
        vault_name: "beta",
        vault: "/vaults/beta",
      }),
    );
    await page
      .locator('[data-testid="app-vault-switch-overlay"]')
      .waitFor({ state: "visible", timeout: 3000 });
    await page.waitForFunction(() => window.__KNOWLET_SWITCH__.readyCalls.length === 1, null, {
      timeout: 4000,
    });
    const elapsed = Date.now() - started;
    assert(elapsed < 2000, `ready should not wait for the timeout — took ${elapsed} ms`);
    // The switch failed and the shell restored this vault.
    await page.evaluate(() => window.__fireTauriEvent("knowlet-vault-switch-end", null));
    await page
      .locator('[data-testid="app-vault-switch-overlay"]')
      .waitFor({ state: "hidden", timeout: 3000 });
  });

  await runTest("text still waiting for autosave is saved before ready", async () => {
    await page.locator(".group").filter({ hasText: "alpha" }).first().click();
    const editor = page.locator('[data-testid="markdown-editor"] .cm-content');
    await editor.waitFor({ state: "visible", timeout: 5000 });
    await editor.click();
    await page.keyboard.press("End");
    await page.keyboard.type(" typed right before switching");
    // Well inside the 800 ms autosave debounce.
    await page.evaluate(() =>
      window.__fireTauriEvent("knowlet-vault-switch-start", {
        vault_name: "beta",
        vault: "/vaults/beta",
      }),
    );
    await page.waitForFunction(() => window.__KNOWLET_SWITCH__.readyCalls.length === 2, null, {
      timeout: 8000,
    });
    const calls = await readyCalls();
    assert(
      calls[1].body.includes("typed right before switching"),
      `the backend had the pending edit when the page reported ready — got ${JSON.stringify(calls[1].body)}`,
    );
    await page.waitForTimeout(1200);
    assert((await readyCalls()).length === 2, "ready is reported once per switch");
  });

  if (env.errors.length > 0) {
    console.log("✗ no console errors");
    for (const e of env.errors) console.log("  ", e.type, e.text);
    process.exitCode = 1;
  } else {
    console.log("✓ no console errors");
  }
} finally {
  await teardown();
  exitAfter();
}
