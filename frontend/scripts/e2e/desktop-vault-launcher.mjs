// E2E: desktop vault launcher (open / delete / update / language) with
// mocked Tauri IPC.

import {
  assert,
  assertConsoleClean,
  exitAfter,
  expectFocused,
  runTest,
  setupTestEnv,
} from "./_fixture.mjs";

const initialRecent = [
  {
    name: "Research Vault",
    parent: "/Users/jolan/Documents",
    path: "/Users/jolan/Documents/Research Vault",
  },
  {
    name: "Archive Vault",
    parent: "/Users/jolan/Documents",
    path: "/Users/jolan/Documents/Archive Vault",
  },
];

// Per-test mock settings, read on every call so a test can change them and
// reload: { uiLanguage?: string | null, update?: "ok" | "fail" }.
const MOCK_CONFIG_KEY = "knowlet-e2e-launcher-mock";

/** Runs in the page before any app code (page.addInitScript). */
function installTauriMock({ recentVaults, configKey }) {
  const recent = [...recentVaults];
  const calls = [];
  const config = () => {
    try {
      return JSON.parse(localStorage.getItem(configKey) ?? "{}");
    } catch {
      return {};
    }
  };
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  globalThis.isTauri = true;
  window.__KNOWLET_TAURI_CALLS__ = calls;
  window.__TAURI_INTERNALS__ = {
    invoke: async (cmd, args = {}) => {
      calls.push({ cmd, args });
      if (cmd === "desktop_ui_language") return config().uiLanguage ?? null;
      if (cmd === "plugin:updater|check") {
        if (!config().update) return null;
        return {
          rid: 7,
          currentVersion: "0.0.27",
          version: "0.0.28",
          date: "2026-12-15 00:00:00 +00:00",
          body: "Fixes a backend that could not start.",
          rawJson: {},
        };
      }
      if (cmd === "plugin:updater|download_and_install") {
        const send = (message) => args.onEvent?.onmessage?.(message);
        send({ event: "Started", data: { contentLength: 1000 } });
        await sleep(400);
        send({ event: "Progress", data: { chunkLength: 400 } });
        await sleep(400);
        // Tauri rejects with the plugin's error string.
        if (config().update === "fail") {
          // Real install errors carry long unbroken temp paths.
          throw "signature verification failed for `/var/folders/p7/f_99nxmj7s16qrxbl0cbpz4r0000gn/T/tauri_updated_appeQcDg8/Knowlet.app.tar.gz`";
        }
        send({ event: "Progress", data: { chunkLength: 600 } });
        send({ event: "Finished" });
        return null;
      }
      if (cmd === "desktop_recent_vaults") return [...recent];
      if (cmd === "desktop_open_vault") {
        await sleep(500);
        // Tauri rejects with the command's Err(String).
        if (window.__KNOWLET_OPEN_VAULT_ERROR__) throw window.__KNOWLET_OPEN_VAULT_ERROR__;
        return {
          backend_url: "http://127.0.0.1:9999",
          vault: args.path,
        };
      }
      if (cmd === "desktop_delete_vault") {
        const idx = recent.findIndex((v) => v.path === args.path);
        if (idx >= 0) recent.splice(idx, 1);
        return {
          forgotten: idx >= 0,
          deleted_local_files: Boolean(args.deleteLocalFiles),
        };
      }
      if (cmd === "desktop_preview_new_vault") {
        const name = String(args.name ?? "");
        const parent = String(args.parent ?? "");
        if (name.includes("/")) {
          return {
            status: "invalid",
            name,
            parent,
            target: "",
            can_create: false,
            requires_empty_dir_confirmation: false,
            message: "vault name cannot contain path separators",
            suggested_name: null,
          };
        }
        return {
          status: "ready",
          name,
          parent,
          target: `${parent}/${name}`,
          can_create: true,
          requires_empty_dir_confirmation: false,
          // Rust's English text; the launcher localizes known statuses.
          message: `Create a new vault folder at ${parent}/${name}`,
          suggested_name: null,
        };
      }
      return null;
    },
    transformCallback: () => 0,
    unregisterCallback: () => {},
    runCallback: () => {},
    callbacks: new Map(),
    convertFileSrc: (filePath) => filePath,
  };
}

const mockOptions = { recentVaults: initialRecent, configKey: MOCK_CONFIG_KEY };

const env = await setupTestEnv({ notes: [], language: "en" });
const { page, browser, baseURL, teardown } = env;

/** (Re)opens the launcher in `target` with the given mock settings. */
async function openLauncher(target, config = {}) {
  if (!target.url().startsWith(baseURL)) {
    await target.goto(`${baseURL}/?desktop-launcher=1`, { waitUntil: "networkidle" });
  }
  await target.evaluate(
    ({ key, value }) => localStorage.setItem(key, JSON.stringify(value)),
    { key: MOCK_CONFIG_KEY, value: config },
  );
  await target.goto(`${baseURL}/?desktop-launcher=1`, { waitUntil: "networkidle" });
}

/** Recorded invokes of `cmd`, with args as JSON (a Channel becomes its id). */
const calls = (target, cmd) =>
  target.evaluate(
    (name) =>
      JSON.parse(
        JSON.stringify(window.__KNOWLET_TAURI_CALLS__.filter((c) => c.cmd === name)),
      ),
    cmd,
  );

try {
  await page.addInitScript(installTauriMock, mockOptions);
  await openLauncher(page);

  await runTest("opening a recent vault shows a blocking switch overlay", async () => {
    await page.getByText("Research Vault").waitFor({ state: "visible", timeout: 3000 });
    await page.getByText("Research Vault").click();

    const overlay = page.locator('[data-testid="desktop-vault-switch-overlay"]');
    await overlay.waitFor({ state: "visible", timeout: 1000 });
    const text = await overlay.textContent();
    assert(
      text?.includes("Opening Research Vault"),
      `switch overlay names the vault being opened — got ${JSON.stringify(text)}`,
    );

    const box = await overlay.boundingBox();
    assert(Boolean(box), "switch overlay has a layout box");
    const hit = await page.evaluate(
      ({ x, y }) =>
        document
          .elementFromPoint(x, y)
          ?.closest('[data-testid="desktop-vault-switch-overlay"]')
          ?.getAttribute("data-testid"),
      {
        x: box.x + box.width / 2,
        y: box.y + box.height / 2,
      },
    );
    assert(hit === "desktop-vault-switch-overlay", `overlay blocks input — got ${hit}`);
    await overlay.waitFor({ state: "hidden", timeout: 3000 });

    const calls = await page.evaluate(() => window.__KNOWLET_TAURI_CALLS__);
    const lastOpen = calls.filter((c) => c.cmd === "desktop_open_vault").at(-1);
    assert(lastOpen?.args?.path === initialRecent[0].path, "open command receives vault path");
  });

  await runTest("a recent vault that fails to open keeps its error on screen", async () => {
    const failure =
      "knowlet backend exited before health check passed (exit status: 1)\n" +
      "Backend log: /Users/jolan/Documents/Research Vault/.knowlet/desktop-backend.log\n" +
      "Recent backend log:\nsqlite3.DatabaseError: database disk image is malformed";
    await page.evaluate((message) => {
      window.__KNOWLET_OPEN_VAULT_ERROR__ = message;
    }, failure);
    const recentCallsBefore = await page.evaluate(
      () => window.__KNOWLET_TAURI_CALLS__.filter((c) => c.cmd === "desktop_recent_vaults").length,
    );

    await page.getByText("Research Vault", { exact: true }).click();
    const overlay = page.locator('[data-testid="desktop-vault-switch-overlay"]');
    await overlay.waitFor({ state: "visible", timeout: 1000 });
    await overlay.waitFor({ state: "hidden", timeout: 3000 });

    const error = page.getByText("knowlet backend exited before health check passed");
    await error.waitFor({ state: "visible", timeout: 1000 });
    const errorText = await error.textContent();
    assert(
      errorText?.includes("database disk image is malformed"),
      `error keeps the backend log tail — got ${JSON.stringify(errorText)}`,
    );
    const box = await error.boundingBox();
    assert(Boolean(box), "error has a layout box");
    const hitsError = await page.evaluate(
      ({ x, y }) => document.elementFromPoint(x, y)?.textContent?.includes("health check") ?? false,
      { x: box.x + box.width / 2, y: box.y + Math.min(box.height / 2, 8) },
    );
    assert(hitsError, "error is not covered by another layer");

    const recentCallsAfter = await page.evaluate(
      () => window.__KNOWLET_TAURI_CALLS__.filter((c) => c.cmd === "desktop_recent_vaults").length,
    );
    assert(recentCallsAfter > recentCallsBefore, "recent list is refreshed after the failure");
    await page
      .getByText("Research Vault", { exact: true })
      .waitFor({ state: "visible", timeout: 3000 });

    // Refreshing the list by hand is how the user dismisses the message.
    await page.getByTitle("Refresh recent vaults").click();
    await error.waitFor({ state: "hidden", timeout: 1000 });
    await page.evaluate(() => {
      window.__KNOWLET_OPEN_VAULT_ERROR__ = undefined;
    });
  });

  await runTest("recent vault delete opens a clear default-safe dialog", async () => {
    await page.getByText("Research Vault").waitFor({ state: "visible", timeout: 3000 });
    await page.getByLabel("Remove Research Vault").click();

    const dialog = page.locator('[data-testid="desktop-delete-vault-dialog"]');
    await dialog.waitFor({ state: "visible", timeout: 3000 });
    const text = await dialog.textContent();
    assert(
      text?.includes("only forgets this vault on this device"),
      `dialog explains default behavior — got ${JSON.stringify(text)}`,
    );
    assert(
      text?.includes("Cloud sync data is kept"),
      `dialog explains cloud data is kept — got ${JSON.stringify(text)}`,
    );
    const confirm = page.locator('[data-testid="desktop-delete-vault-confirm"]');
    assert((await confirm.textContent())?.includes("Remove from List"), "default action forgets only");
  });

  await runTest("confirming without checkbox forgets the vault only", async () => {
    await page.locator('[data-testid="desktop-delete-vault-confirm"]').click();
    await page.locator('[data-testid="desktop-delete-vault-dialog"]').waitFor({
      state: "hidden",
      timeout: 3000,
    });
    assert(
      (await page.getByText("Research Vault").count()) === 0,
      "deleted recent vault row disappears",
    );
    assert(
      (await page.getByText("Archive Vault").count()) === 1,
      "other recent vault remains",
    );
    const calls = await page.evaluate(() => window.__KNOWLET_TAURI_CALLS__);
    const lastDelete = calls.filter((c) => c.cmd === "desktop_delete_vault").at(-1);
    assert(lastDelete?.args?.path === initialRecent[0].path, "delete command receives vault path");
    assert(lastDelete?.args?.deleteLocalFiles === false, "default does not delete local files");
  });

  await runTest("checkbox switches confirmation to move local folder to Trash", async () => {
    await page.getByLabel("Remove Archive Vault").click();
    await page.locator('[data-testid="desktop-delete-local-files"]').check();
    const confirm = page.locator('[data-testid="desktop-delete-vault-confirm"]');
    assert((await confirm.textContent())?.includes("Move to Trash"), "checked action changes label");
    await confirm.click();
    await page.locator('[data-testid="desktop-delete-vault-dialog"]').waitFor({
      state: "hidden",
      timeout: 3000,
    });

    const calls = await page.evaluate(() => window.__KNOWLET_TAURI_CALLS__);
    const lastDelete = calls.filter((c) => c.cmd === "desktop_delete_vault").at(-1);
    assert(lastDelete?.args?.path === initialRecent[1].path, "trash command receives vault path");
    assert(lastDelete?.args?.deleteLocalFiles === true, "checked action requests local trash");
    await page.getByText("No recent vaults yet.").waitFor({ state: "visible", timeout: 3000 });
  });

  await runTest("launcher panel is opaque and hit-testable", async () => {
    const panel = page.locator('[data-testid="desktop-recent-vaults-panel"]');
    const background = await panel.evaluate((el) => getComputedStyle(el).backgroundColor);
    assert(background !== "rgba(0, 0, 0, 0)", `panel has opaque background: ${background}`);

    const box = await panel.boundingBox();
    assert(Boolean(box), "recent panel has a layout box");
    const hit = await page.evaluate(({ x, y }) => {
      const el = document.elementFromPoint(x, y);
      return el?.closest('[data-testid="desktop-recent-vaults-panel"]')?.getAttribute("data-testid");
    }, {
      x: box.x + box.width / 2,
      y: box.y + box.height / 2,
    });
    assert(hit === "desktop-recent-vaults-panel", `elementFromPoint hits panel — got ${hit}`);
  });

  // DESK-8: when a release's backend cannot start, the launcher is the only
  // window left, so it must offer the update itself.
  const updateControl = page.locator('[data-testid="launcher-update-button"]');

  await runTest("launcher checks for updates silently and keeps a manual check", async () => {
    await openLauncher(page);
    await updateControl.waitFor({ state: "visible", timeout: 3000 });
    await page.waitForFunction(
      () =>
        document.querySelector('[data-testid="launcher-update-button"]')?.dataset
          .updateState === "up-to-date",
      null,
      { timeout: 5000 },
    );
    assert(
      (await calls(page, "plugin:updater|check")).length === 1,
      "one silent check after the launcher opens",
    );
    const text = (await updateControl.textContent())?.trim();
    assert(text === "Check for updates", `quiet control — got ${JSON.stringify(text)}`);
  });

  await runTest("a pending update shows in the launcher and installs from there", async () => {
    await openLauncher(page, { update: "ok" });
    await updateControl
      .filter({ hasText: "Update to 0.0.28" })
      .waitFor({ state: "visible", timeout: 5000 });
    const box = await updateControl.boundingBox();
    const hit = await page.evaluate(
      ({ x, y }) =>
        Boolean(document.elementFromPoint(x, y)?.closest('[data-testid="launcher-update-button"]')),
      { x: box.x + box.width / 2, y: box.y + box.height / 2 },
    );
    assert(hit, "update control is not covered by another layer");

    await updateControl.click();
    const dialog = page.locator('[data-testid="desktop-update-dialog"]');
    await dialog.waitFor({ state: "visible", timeout: 3000 });
    const dialogText = await dialog.textContent();
    assert(
      dialogText?.includes("Current 0.0.27 → available 0.0.28"),
      `dialog names both versions — got ${JSON.stringify(dialogText)}`,
    );
    assert(
      dialogText?.includes("Fixes a backend that could not start."),
      "dialog shows the release notes",
    );
    const background = await dialog.evaluate((el) => getComputedStyle(el).backgroundColor);
    assert(background !== "rgba(0, 0, 0, 0)", `dialog is opaque: ${background}`);
    assert(
      (await calls(page, "plugin:updater|check")).length === 1,
      "opening a found update does not check again",
    );

    await page.locator('[data-testid="desktop-update-install"]').click();
    await page
      .locator('[data-testid="desktop-update-progress"]')
      .waitFor({ state: "visible", timeout: 2000 });
    await page.waitForFunction(
      () => window.__KNOWLET_TAURI_CALLS__.some((c) => c.cmd === "plugin:process|restart"),
      null,
      { timeout: 5000 },
    );
    const installs = await calls(page, "plugin:updater|download_and_install");
    assert(
      installs.length === 1 && installs[0].args.rid === 7,
      `installs the update that was found — got ${JSON.stringify(installs)}`,
    );
  });

  await runTest("a failed update keeps its error in the launcher and can be retried", async () => {
    await openLauncher(page, { update: "fail" });
    await updateControl
      .filter({ hasText: "Update to 0.0.28" })
      .waitFor({ state: "visible", timeout: 5000 });
    await updateControl.click();
    await page.locator('[data-testid="desktop-update-install"]').click();

    const error = page.locator('[data-testid="desktop-update-error"]');
    await error.waitFor({ state: "visible", timeout: 3000 });
    assert(
      (await error.textContent())?.includes("signature verification failed"),
      "dialog shows why the install failed",
    );
    const fit = await page.evaluate(() => {
      const dialog = document.querySelector('[data-testid="desktop-update-dialog"]');
      const box = dialog.getBoundingClientRect();
      const overflowing = [...dialog.querySelectorAll("*")]
        .filter((el) => el.getBoundingClientRect().right > box.right + 1)
        .map((el) => el.getAttribute("data-testid") ?? el.tagName);
      return { overflowing, phase: dialog.textContent ?? "" };
    });
    assert(
      fit.overflowing.length === 0,
      `a long error stays inside the dialog — overflowing: ${JSON.stringify(fit.overflowing)}`,
    );
    assert(
      !/Update check failed/.test(fit.phase) && /Update failed/.test(fit.phase),
      `an install failure is not labelled as a failed check: ${fit.phase}`,
    );
    assert(
      (await calls(page, "plugin:process|restart")).length === 0,
      "a failed install does not restart",
    );

    await page.locator('[data-testid="desktop-update-check"]').click();
    await page.waitForFunction(
      () => document.querySelector('[data-testid="desktop-update-install"]')?.disabled === false,
      null,
      { timeout: 3000 },
    );
    await page.keyboard.press("Escape");
    await page
      .locator('[data-testid="desktop-update-dialog"]')
      .waitFor({ state: "hidden", timeout: 2000 });
    await expectFocused(page, updateControl, "focus returns to the update control");
    await updateControl
      .filter({ hasText: "Update to 0.0.28" })
      .waitFor({ state: "visible", timeout: 2000 });
  });

  // DESK-9: the launcher has no backend, so it takes the language of the
  // vault it would reopen, else the system's.
  await runTest("launcher speaks the language of the vault it would reopen", async () => {
    await openLauncher(page, { uiLanguage: "zh" });
    await page
      .getByRole("heading", { name: "选择笔记库" })
      .waitFor({ state: "visible", timeout: 3000 });
    assert(
      (await page.evaluate(() => document.documentElement.lang)) === "zh",
      "<html lang> follows the launcher language",
    );
    const body = await page.evaluate(() => document.body.innerText);
    for (const text of ["最近打开", "新建笔记库", "打开已有笔记库", "从 Drive 恢复"]) {
      assert(body.includes(text), `shows ${text}`);
    }
    for (const text of ["Choose a Vault", "Recent Vaults", "Create New Vault", "Restore from Drive"]) {
      assert(!body.includes(text), `no English ${JSON.stringify(text)} left`);
    }
    await updateControl
      .filter({ hasText: "检查更新" })
      .waitFor({ state: "visible", timeout: 3000 });

    // Known preview statuses are localized; Rust's error text is shown as is.
    await page.getByPlaceholder("/Users/you/Documents").fill("/Users/jolan/Documents");
    const preview = page.locator('[data-testid="desktop-new-vault-preview"]');
    await preview
      .filter({ hasText: "将在 /Users/jolan/Documents/我的 Knowlet 新建笔记库文件夹" })
      .waitFor({ state: "visible", timeout: 3000 });
    await page.getByLabel("名称", { exact: true }).fill("a/b");
    await preview
      .filter({ hasText: "vault name cannot contain path separators" })
      .waitFor({ state: "visible", timeout: 3000 });

    await page.getByText("Research Vault", { exact: true }).click();
    const overlay = page.locator('[data-testid="desktop-vault-switch-overlay"]');
    await overlay.waitFor({ state: "visible", timeout: 1000 });
    const overlayText = await overlay.textContent();
    assert(
      overlayText?.includes("正在打开“Research Vault”") &&
        overlayText.includes("正在启动本地后端"),
      `switch overlay is localized — got ${JSON.stringify(overlayText)}`,
    );
    await overlay.waitFor({ state: "hidden", timeout: 3000 });

    await page.getByLabel("移除“Archive Vault”").click();
    const dialog = page.locator('[data-testid="desktop-delete-vault-dialog"]');
    await dialog.waitFor({ state: "visible", timeout: 3000 });
    assert(
      (await dialog.textContent())?.includes("只会让 Knowlet 在这台设备上忘记这个笔记库"),
      "delete dialog is localized",
    );
    await dialog.getByText("取消", { exact: true }).click();
    await dialog.waitFor({ state: "hidden", timeout: 2000 });
  });

  await runTest("launcher falls back to the system language", async () => {
    // A language the app does not ship counts as unknown.
    await openLauncher(page, { uiLanguage: "fr" });
    await page
      .getByRole("heading", { name: "Choose a Vault" })
      .waitFor({ state: "visible", timeout: 3000 });

    const zhContext = await browser.newContext({
      locale: "zh-CN",
      viewport: { width: 1400, height: 900 },
    });
    try {
      const zhPage = await zhContext.newPage();
      zhPage.on("console", (m) => {
        if (m.type() === "error") env.errors.push({ type: "error", text: m.text() });
      });
      zhPage.on("pageerror", (e) => env.errors.push({ type: "pageerror", text: String(e) }));
      await zhPage.addInitScript(installTauriMock, mockOptions);

      await openLauncher(zhPage, { uiLanguage: null });
      await zhPage
        .getByRole("heading", { name: "选择笔记库" })
        .waitFor({ state: "visible", timeout: 3000 });
      assert(
        (await calls(zhPage, "desktop_ui_language")).length === 1,
        "launcher asks for the vault language",
      );

      // A vault's own language wins over the system's.
      await openLauncher(zhPage, { uiLanguage: "en" });
      await zhPage
        .getByRole("heading", { name: "Choose a Vault" })
        .waitFor({ state: "visible", timeout: 3000 });
    } finally {
      await zhContext.close();
    }
  });

  assertConsoleClean(env);
  console.log("✓ no console errors");
} finally {
  await teardown();
  exitAfter();
}
