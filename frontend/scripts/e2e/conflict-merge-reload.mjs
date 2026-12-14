/**
 * After a conflict merge is saved, the open editor must show the
 * merged text, and the next autosave must build on it.
 *
 * Regression: the merge dialog only invalidated the sync-status
 * caches. The editor kept the pre-merge local text, and the next
 * keystroke autosaved it over the merged file (resolve-merge keeps
 * `updated_at` at max(mine, theirs), so the stale-save check passed
 * and no conflict notice appeared).
 *
 * Runs against the real resolve-merge endpoint through the dev
 * seed-conflict path (KNOWLET_DEV=1); only note-status is mocked so
 * the conflict badge shows without a Drive connection.
 */

import { assert, assertConsoleClean, exitAfter, expectRow, runTest, setupTestEnv } from "./_fixture.mjs";

process.env.KNOWLET_DEV = "1";

const env = await setupTestEnv({
  notes: [{ title: "merge-me", body: "line one\nMINE line\nline three" }],
  language: "en",
});
const { page, baseURL, teardown } = env;

const editorText = () =>
  page.evaluate(() =>
    Array.from(
      document.querySelectorAll('[data-testid="markdown-editor"] .cm-content .cm-line'),
    )
      .map((l) => l.textContent)
      .join("\n"),
  );
const getNote = async (id) => (await fetch(`${baseURL}/api/notes/${id}`)).json();

try {
  const tree = await (await fetch(`${baseURL}/api/tree`)).json();
  const flat = [];
  const walk = (n) => {
    for (const x of n.notes ?? []) flat.push(x);
    for (const f of n.folders ?? []) walk(f);
  };
  walk(tree);
  const id = flat.find((n) => n.title === "merge-me").id;

  // The remote side: same file with the middle line changed and an
  // older updated_at, so the merged file keeps the local updated_at.
  const local = await getNote(id);
  const seed = await fetch(`${baseURL}/api/sync/dev-seed-conflict/${id}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      remote_text: [
        "---",
        `id: ${id}`,
        "title: merge-me",
        `created_at: '${local.created_at}'`,
        "updated_at: '2020-01-01T00:00:00Z'",
        "---",
        "",
        "line one",
        "THEIRS line",
        "line three",
        "",
      ].join("\n"),
    }),
  });
  assert(seed.ok, `dev-seed-conflict failed: ${seed.status}`);

  await page.route("**/api/sync/note-status/**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        state: "conflict",
        last_synced_at: "2026-05-10T12:00:00Z",
        drive_file_id: "x",
        last_known_revision: "a",
        current_drive_revision: "b",
        detail: null,
      }),
    }),
  );

  await page.goto(baseURL, { waitUntil: "networkidle" });
  await (await expectRow(page, "merge-me")).click();
  await page
    .locator('[data-testid="markdown-editor"] .cm-content')
    .waitFor({ state: "visible", timeout: 5000 });

  await runTest("saving a merge reloads the merged text into the editor", async () => {
    assert((await editorText()).includes("MINE line"), "editor should start on the local text");
    await page.locator('[data-testid="sync-status-badge"][data-state="conflict"]').first().click();
    await page.locator('[data-testid="conflict-merge-dialog"]').waitFor({ state: "visible" });
    await page.locator('[data-testid="merge-all-theirs"]').click();
    await page.locator('[data-testid="merge-save"]').click();
    await page.locator('[data-testid="conflict-merge-dialog"]').waitFor({ state: "detached" });

    const onDisk = await getNote(id);
    assert(onDisk.body.includes("THEIRS line"), `merge not on disk: ${JSON.stringify(onDisk.body)}`);
    await page.waitForFunction(
      () =>
        Array.from(document.querySelectorAll('[data-testid="markdown-editor"] .cm-line'))
          .map((l) => l.textContent)
          .join("\n")
          .includes("THEIRS line"),
      undefined,
      { timeout: 3000 },
    ).catch(() => {});
    const text = await editorText();
    assert(
      text.includes("THEIRS line") && !text.includes("MINE line"),
      `editor must show the merged text, got ${JSON.stringify(text)}`,
    );
  });

  await runTest("the next autosave builds on the merged file", async () => {
    await page.locator('[data-testid="markdown-editor"] .cm-content').click();
    await page.keyboard.press("Meta+End");
    await page.keyboard.type(" edited");
    // AUTOSAVE_DEBOUNCE_MS is 800; give the PUT time to land.
    await page.waitForTimeout(2000);
    const after = await getNote(id);
    assert(
      after.body.includes("THEIRS line") && !after.body.includes("MINE line"),
      `autosave overwrote the merge with the old local text: ${JSON.stringify(after.body)}`,
    );
    assert(after.body.includes("edited"), `the new keystrokes must be saved: ${JSON.stringify(after.body)}`);
    assert(
      (await page.locator('[data-testid="note-conflict-notice"]').count()) === 0,
      "a clean merge must not raise the changed-on-disk notice",
    );
  });

  await runTest("console clean", async () => {
    assertConsoleClean(env);
  });

  await teardown();
  exitAfter(0);
} catch (e) {
  console.error("conflict-merge-reload e2e failed:", e);
  console.error(env.backendLog().slice(-3000));
  await teardown();
  exitAfter(1);
}
