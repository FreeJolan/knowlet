// E2E: Cmd+P palette opens, fuzzy-matches, jumps.

import { assert, exitAfter, runTest, setupTestEnv } from "./_fixture.mjs";

const env = await setupTestEnv({
  notes: [
    { title: "alpha note", body: "alpha body" },
    { title: "beta thing" },
    { title: "knowlet design", folder: "projects" },
    // Same title in the same folder: told apart only by id.
    { title: "Meeting", body: "first meeting body", folder: "meetings" },
    { title: "Meeting", body: "second meeting body", folder: "meetings" },
  ],
  folders: ["projects", "meetings"],
  language: "en",
});
const { page, baseURL, teardown } = env;

try {
  await page.goto(baseURL, { waitUntil: "networkidle" });
  await page.waitForTimeout(500);

  await runTest("Cmd+P opens palette and lists notes", async () => {
    await page.keyboard.press("Meta+P");
    await page.waitForTimeout(300);
    const input = page.locator('[cmdk-input], input[placeholder*="title" i]').first();
    await input.waitFor({ state: "visible", timeout: 3000 });
    // After typing "knowlet", only "knowlet design" should match.
    await input.fill("knowlet");
    await page.waitForTimeout(200);
    const items = await page
      .locator('[cmdk-item], [role="option"]')
      .allInnerTexts();
    assert(
      items.some((t) => /knowlet design/i.test(t)),
      "knowlet design row visible",
    );
    assert(
      !items.some((t) => /beta thing/i.test(t)),
      "beta thing filtered out",
    );
    // Press Enter to jump
    await page.keyboard.press("Enter");
    await page.waitForTimeout(500);
    // Right pane is now the CodeMirror editor — locate by the wrapping
    // testid added in Phase 1 B and read the editor content via .cm-content.
    const editor = page.locator('[data-testid="markdown-editor"] .cm-content');
    await editor.waitFor({ state: "visible", timeout: 3000 });
    const body = (await editor.textContent()) ?? "";
    assert(
      body.length > 0,
      `right pane shows editor with note content — got "${body.slice(0, 60)}"`,
    );
  });

  const editorText = async () => {
    const editor = page.locator('[data-testid="markdown-editor"] .cm-content');
    await editor.waitFor({ state: "visible", timeout: 3000 });
    return (await editor.textContent()) ?? "";
  };
  const openPaletteWith = async (text) => {
    await page.locator("body").click();
    await page.keyboard.press("Meta+P");
    const input = page.locator("[cmdk-input]").first();
    await input.waitFor({ state: "visible", timeout: 3000 });
    await input.fill(text);
    await page.waitForTimeout(200);
  };
  const selectedIndex = () =>
    page.evaluate(() =>
      Array.from(document.querySelectorAll("[cmdk-item]")).findIndex(
        (el) => el.getAttribute("aria-selected") === "true",
      ),
    );

  await runTest("notes with the same title and folder can each be picked by keyboard", async () => {
    await openPaletteWith("Meeting");
    const rows = await page.locator("[cmdk-item]").allInnerTexts();
    assert(
      rows.filter((t) => /Meeting/.test(t)).length === 2,
      `both Meeting notes listed, got ${JSON.stringify(rows)}`,
    );
    assert(!rows.some((t) => /beta thing/.test(t)), "title search still filters");
    assert((await selectedIndex()) === 0, "first row selected");
    await page.keyboard.press("Enter");
    await page.waitForTimeout(400);
    const first = await editorText();

    await openPaletteWith("Meeting");
    await page.keyboard.press("ArrowDown");
    assert((await selectedIndex()) === 1, "ArrowDown moves to the second Meeting");
    await page.keyboard.press("Enter");
    await page.waitForTimeout(400);
    const second = await editorText();
    assert(
      /first meeting body|second meeting body/.test(first) &&
        /first meeting body|second meeting body/.test(second) &&
        first !== second,
      `Enter must open the selected note, got first=${JSON.stringify(first)} second=${JSON.stringify(second)}`,
    );
  });

  await runTest("a folder name still finds its notes", async () => {
    await openPaletteWith("projects");
    const rows = await page.locator("[cmdk-item]").allInnerTexts();
    assert(rows.some((t) => /knowlet design/.test(t)), `got ${JSON.stringify(rows)}`);
    await page.keyboard.press("Escape");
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
