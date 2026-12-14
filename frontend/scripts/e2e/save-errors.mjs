/**
 * Save / run actions that the server refuses say why, instead of doing
 * nothing (2026-12 audit):
 *   - draft edit dialog: Save & Approve with the body cleared
 *   - quick action editor: saving a folder the server rejects
 *   - quick actions manager: running an action whose title renders empty
 *   - settings → AI: saving the model config when the server fails
 * Each case then takes the working path to show the error clears.
 */

import { assert, assertConsoleClean, exitAfter, runTest, setupTestEnv } from "./_fixture.mjs";

const env = await setupTestEnv({ notes: [], language: "en" });
const { page, baseURL, teardown } = env;

page.setDefaultTimeout(5000);

const api = async (method, path, data) => {
  const r = await page.request.fetch(`${baseURL}${path}`, { method, data });
  if (!r.ok()) throw new Error(`${method} ${path} failed: ${r.status()} ${await r.text()}`);
  return r.json();
};

try {
  await api("POST", "/api/capture/decide", {
    capsule: { title: "Draft to approve", body: "Some body.", source: null },
    decision: "defer",
    defer_kind: "reference",
  });
  const emptyTitleAction = await api("POST", "/api/quick-actions", {
    name: "Empty title action",
    description: null,
    shortcut: null,
    params: { kind: "create_note", folder: "", title_template: "", content_template_id: null },
  });

  // Each case starts from a fresh page so one failure can't leave a
  // dialog up for the next.
  const fresh = () => page.goto(baseURL, { waitUntil: "networkidle" });

  await runTest("draft dialog: a refused Save & Approve shows the reason", async () => {
    await fresh();
    await page.locator("body").click();
    await page.keyboard.press("Meta+I");
    await page.locator('[data-testid="drafts-focus-mode"]').waitFor({ state: "visible" });
    const row = page.locator('[data-testid^="draft-row-"]').filter({ hasText: "Draft to approve" });
    await row.locator('[data-testid^="draft-edit-"]').click();
    await page.locator('[data-testid="draft-edit-dialog"]').waitFor({ state: "visible" });
    await page.locator('[data-testid="draft-edit-body"]').fill("");
    await page.locator('[data-testid="draft-edit-save-approve"]').click();
    const alert = page.locator('[data-testid="draft-edit-error"]');
    await alert.waitFor({ state: "visible" });
    const text = (await alert.textContent()) ?? "";
    assert(/body is required/i.test(text), `error must carry the server's reason, got "${text}"`);
    assert(
      await page.locator('[data-testid="draft-edit-dialog"]').isVisible(),
      "the dialog stays open so the user can fix the draft",
    );

    // Fix it and save: the error goes away and the draft is updated.
    await page.locator('[data-testid="draft-edit-body"]').fill("Fixed body.");
    await page.locator('[data-testid="draft-edit-save"]').click();
    await page.locator('[data-testid="draft-edit-dialog"]').waitFor({ state: "detached" });
    const drafts = await api("GET", "/api/drafts");
    const saved = drafts.find((d) => d.title === "Draft to approve");
    assert(saved?.body?.includes("Fixed body."), `draft saved, got ${JSON.stringify(saved)}`);
    await page.keyboard.press("Escape");
    await page.locator('[data-testid="drafts-focus-mode"]').waitFor({ state: "detached" });
  });

  await runTest("quick action editor: a refused folder shows the reason", async () => {
    await fresh();
    await page.locator('[data-testid="header-quick-actions-button"]').click();
    await page.locator('[data-testid="quick-actions-manager"]').waitFor({ state: "visible" });
    await page.locator('[data-testid="quick-actions-new"]').click();
    await page.locator('[data-testid="quick-actions-editor"]').waitFor({ state: "visible" });
    await page.locator('[data-testid="editor-name"]').fill("Hidden folder action");
    await page.locator('[data-testid="editor-folder"]').fill(".x");
    await page.locator('[data-testid="editor-title-template"]').fill("Daily {{date}}");
    await page.locator('[data-testid="editor-save"]').click();
    const alert = page.locator('[data-testid="editor-error"]');
    await alert.waitFor({ state: "visible" });
    const text = (await alert.textContent()) ?? "";
    assert(/cannot start with '\.'/.test(text), `error must carry the server's reason, got "${text}"`);
    assert(
      await page.locator('[data-testid="quick-actions-editor"]').isVisible(),
      "the editor stays open with the user's input",
    );

    await page.locator('[data-testid="editor-folder"]').fill("daily");
    await page.locator('[data-testid="editor-save"]').click();
    await page.locator('[data-testid="quick-actions-editor"]').waitFor({ state: "detached" });
    await page
      .locator('[data-testid="quick-actions-row"]')
      .filter({ hasText: "Hidden folder action" })
      .waitFor({ state: "visible" });
  });

  await runTest("quick actions manager: a refused run shows the reason", async () => {
    await fresh();
    await page.locator('[data-testid="header-quick-actions-button"]').click();
    await page.locator('[data-testid="quick-actions-manager"]').waitFor({ state: "visible" });
    await page
      .locator(`[data-testid="quick-actions-run"][data-action-id="${emptyTitleAction.id}"]`)
      .click();
    const alert = page.locator('[data-testid="quick-actions-error"]');
    await alert.waitFor({ state: "visible" });
    const text = (await alert.textContent()) ?? "";
    assert(/rendered title is empty/.test(text), `error must carry the server's reason, got "${text}"`);
    assert(
      await page.locator('[data-testid="quick-actions-manager"]').isVisible(),
      "the manager stays open",
    );
    await page.keyboard.press("Escape");
    await page.locator('[data-testid="quick-actions-manager"]').waitFor({ state: "detached" });
  });

  await runTest("settings: a failed AI config save shows the reason", async () => {
    let failNext = true;
    await page.route("**/api/llm/config", async (route) => {
      if (route.request().method() === "PUT" && failNext) {
        failNext = false;
        await route.fulfill({
          status: 500,
          contentType: "application/json",
          body: JSON.stringify({ detail: "E2E: config file is read-only" }),
        });
        return;
      }
      await route.fallback();
    });
    await fresh();
    await page.locator('[data-testid="header-settings-button"]').click();
    await page.locator('[data-testid="settings-tab-ai"]').click();
    await page.locator('[data-testid="llm-model-input"]').fill("e2e-model");
    await page.locator('[data-testid="llm-save"]').click();
    const alert = page.locator('[data-testid="llm-save-error"]');
    await alert.waitFor({ state: "visible" });
    const text = (await alert.textContent()) ?? "";
    assert(text.includes("E2E: config file is read-only"), `got "${text}"`);

    await page.locator('[data-testid="llm-save"]').click();
    await alert.waitFor({ state: "detached" });
    const cfg = await api("GET", "/api/llm/config");
    assert(cfg.model === "e2e-model", `retry saved the model, got ${JSON.stringify(cfg.model)}`);
  });

  await runTest("console clean", async () => {
    assertConsoleClean(env, {
      // The refused requests above.
      allowMessages: ["status of 400", "status of 500"],
    });
  });

  await teardown();
  exitAfter();
} catch (e) {
  console.error("save-errors e2e failed:", e);
  console.error(env.backendLog().slice(-3000));
  await teardown();
  exitAfter(1);
}
