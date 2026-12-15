// E2E: the main window's vault-switch overlay speaks the vault's language.
// The desktop shell emits knowlet-vault-switch-start/-end to the main window
// while it starts the next vault's backend; Tauri events are mocked here.

import {
  assert,
  assertConsoleClean,
  exitAfter,
  runTest,
  setupTestEnv,
} from "./_fixture.mjs";

const env = await setupTestEnv({ notes: [{ title: "x" }], language: "zh" });
const { page, baseURL, teardown } = env;

try {
  await page.addInitScript(() => {
    const callbacks = new Map();
    const listeners = new Map();
    let nextId = 1;
    globalThis.isTauri = true;
    window.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: () => {} };
    window.__TAURI_INTERNALS__ = {
      invoke: async (cmd, args = {}) => {
        if (cmd === "plugin:event|listen") {
          listeners.set(args.handler, args.event);
          return args.handler;
        }
        if (cmd === "plugin:event|unlisten") {
          listeners.delete(args.eventId);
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
    // What the Rust side's app.emit_to(WINDOW_MAIN, ...) delivers.
    window.__KNOWLET_EMIT__ = (event, payload) => {
      for (const [id, name] of listeners) {
        if (name === event) callbacks.get(id)?.({ event, id, payload });
      }
    };
  });

  await page.goto(baseURL, { waitUntil: "networkidle" });
  await page
    .locator('[data-testid="file-tree-heading"]')
    .first()
    .waitFor({ state: "visible", timeout: 5000 });

  const overlay = page.locator('[data-testid="app-vault-switch-overlay"]');

  await runTest("vault-switch overlay follows the main window language", async () => {
    await page.waitForFunction(() => document.documentElement.lang === "zh", null, {
      timeout: 3000,
    });
    await page.evaluate(() =>
      window.__KNOWLET_EMIT__("knowlet-vault-switch-start", {
        vault_name: "Research Vault",
        vault: "/Users/jolan/Documents/Research Vault",
      }),
    );
    await overlay.waitFor({ state: "visible", timeout: 2000 });
    const text = await overlay.textContent();
    assert(
      text?.includes("正在打开“Research Vault”") && text.includes("正在启动新的本地后端"),
      `overlay is localized — got ${JSON.stringify(text)}`,
    );
    assert(!/Opening|Starting/.test(text ?? ""), "no English left in the overlay");

    const card = overlay.locator("div").first();
    const background = await card.evaluate((el) => getComputedStyle(el).backgroundColor);
    assert(background !== "rgba(0, 0, 0, 0)", `overlay card is opaque: ${background}`);
    const box = await overlay.boundingBox();
    const hit = await page.evaluate(
      ({ x, y }) =>
        document
          .elementFromPoint(x, y)
          ?.closest('[data-testid="app-vault-switch-overlay"]')
          ?.getAttribute("data-testid"),
      { x: box.x + box.width / 2, y: box.y + box.height / 2 },
    );
    assert(hit === "app-vault-switch-overlay", `overlay blocks input — got ${hit}`);

    await page.evaluate(() => window.__KNOWLET_EMIT__("knowlet-vault-switch-end", null));
    await overlay.waitFor({ state: "hidden", timeout: 2000 });
  });

  await runTest("overlay without a vault name still reads naturally", async () => {
    await page.evaluate(() => window.__KNOWLET_EMIT__("knowlet-vault-switch-start", {}));
    await overlay.waitFor({ state: "visible", timeout: 2000 });
    const text = await overlay.textContent();
    assert(text?.includes("正在打开笔记库"), `unnamed vault — got ${JSON.stringify(text)}`);
    await page.evaluate(() => window.__KNOWLET_EMIT__("knowlet-vault-switch-end", null));
    await overlay.waitFor({ state: "hidden", timeout: 2000 });
  });

  assertConsoleClean(env);
  console.log("✓ no console errors");
} finally {
  await teardown();
  exitAfter();
}
