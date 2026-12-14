/**
 * Regression suite for the 2026-12 editor-core audit batch.
 *
 * Covers:
 *   - FE1-2  layout changes (⌘J, right-rail toggle, crossing 900 px with
 *            Discuss open) and switching notes away and back while a save
 *            is in flight keep the typed text, and the next edit saves
 *            without a false "changed on disk" conflict
 *   - FE1-3  typing in split mode does not reconfigure CodeMirror (no new
 *            style rules per keystroke)
 *   - FE1-4  an image upload / `/` template insert that finishes after the
 *            user switched notes lands in the saved note (no stuck marker)
 *   - FE1-5  inline-edit inputs ignore the IME Enter that arrives with
 *            keyCode 229 but isComposing=false (WKWebView)
 *   - FE1-6  a top-level drop in the Templates tab keeps the item inside
 *            `_templates`
 *   - FE1-7  split-mode scroll sync keeps working after switching notes
 *   - FE1-8  adding the first tag / alias keeps the input open
 *   - FE1-9  `/` template insert fills {{date}} with the local date
 *   - FE1-10 on macOS Ctrl+N / Ctrl+P stay editor line navigation
 *   - FE1-11 failed tree rename / move / delete show the server's error
 */

import {
  assert,
  assertConsoleClean,
  exitAfter,
  runTest as runFixtureTest,
  setupTestEnv,
} from "./_fixture.mjs";

// E2E_ONLY=<substring> runs just the matching scenarios while iterating.
const only = process.env.E2E_ONLY;
const runTest = (name, fn) =>
  !only || name.includes(only) ? runFixtureTest(name, fn) : Promise.resolve();

const PNG_BASE64 =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=";

function longBody(tag) {
  const s = [];
  for (let i = 1; i <= 8; i++) {
    s.push(`## ${tag}H${i}`);
    for (let j = 1; j <= 8; j++) s.push(`${tag} section ${i} para ${j}.`);
  }
  return s.join("\n");
}

const env = await setupTestEnv({
  notes: [
    { title: "remount-discuss", body: "discuss seed" },
    { title: "remount-rail", body: "rail seed" },
    { title: "remount-width", body: "width seed" },
    { title: "remount-tab", body: "tab seed" },
    { title: "tab-other", body: "other body" },
    { title: "split-typing", body: "split seed" },
    { title: "upload-src", body: "upload seed" },
    { title: "upload-away", body: "away body" },
    { title: "tpl-target", body: "tpl seed" },
    { title: "slowtpl", body: "SLOW TEMPLATE BODY", folder: "_templates" },
    { title: "datetpl", body: "date={{date}}", folder: "_templates" },
    { title: "date-target", body: "date seed" },
    { title: "ime-title", body: "ime body" },
    { title: "tplRoot", body: "root template", folder: "_templates" },
    { title: "tplNested", body: "nested template", folder: "_templates/sub" },
    { title: "longA", body: longBody("A") },
    { title: "longB", body: longBody("B") },
    { title: "untagged", body: "no tags here" },
    { title: "unaliased", body: "no aliases here" },
    { title: "emacs-keys", body: "line one\nline two\nline three" },
    { title: "fail-note", body: "fail body", folder: "fail-src" },
  ],
  folders: ["fail-src", "fail-dst"],
  language: "en",
});
const { page, baseURL, teardown } = env;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** Route handlers can outlive the test that installed them; a late
 *  continue / fulfill on a settled route must not crash the suite. */
function safeRoute(handler) {
  return async (route) => {
    try {
      await handler(route);
    } catch {
      // route already handled / page torn down
    }
  };
}

function treeRow(title, p = page) {
  const escaped = title.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return p
    .locator('[role="tree"] .group')
    .filter({ hasText: new RegExp(`^${escaped}$`) })
    .first();
}

function editor(p = page) {
  return p.locator('[data-testid="markdown-editor"] .cm-content');
}

async function openNote(title, p = page) {
  const row = treeRow(title, p);
  await row.waitFor({ state: "visible", timeout: 3000 });
  await row.click();
  await p
    .locator('[data-testid="note-title"]')
    .filter({ hasText: title })
    .waitFor({ state: "visible", timeout: 3000 });
  await editor(p).waitFor({ state: "visible", timeout: 3000 });
}

/** Click into the editor and put the caret at the end of the doc. */
async function caretToEnd(p = page) {
  await editor(p).click();
  await p.keyboard.press("ControlOrMeta+End");
}

async function editorText(p = page) {
  return (await editor(p).first().textContent()) ?? "";
}

async function flatTree() {
  const r = await page.request.get(`${baseURL}/api/tree`);
  const tree = await r.json();
  const flat = [];
  const walk = (node) => {
    for (const n of node.notes ?? []) flat.push(n);
    for (const f of node.folders ?? []) walk(f);
  };
  walk(tree);
  return { tree, flat };
}

async function noteIdByTitle(title) {
  const { flat } = await flatTree();
  const hit = flat.find((n) => n.title === title);
  if (!hit) throw new Error(`note "${title}" not in tree`);
  return hit.id;
}

async function serverNote(id) {
  const r = await page.request.get(`${baseURL}/api/notes/${id}`);
  return r.json();
}

async function waitForServer(id, pred, timeoutMs, label) {
  const t0 = Date.now();
  let snap = null;
  while (Date.now() - t0 < timeoutMs) {
    snap = await serverNote(id);
    if (pred(snap)) return snap;
    await sleep(150);
  }
  throw new Error(
    `timed out waiting for ${label}; server has ${JSON.stringify({
      title: snap?.title,
      body: snap?.body,
      tags: snap?.tags,
      aliases: snap?.aliases,
    })}`,
  );
}

async function waitForEditor(pred, timeoutMs, label, p = page) {
  const t0 = Date.now();
  let text = "";
  while (Date.now() - t0 < timeoutMs) {
    if ((await editor(p).count()) > 0) {
      text = await editorText(p);
      if (pred(text)) return text;
    }
    await sleep(60);
  }
  throw new Error(`timed out waiting for ${label}; editor shows ${JSON.stringify(text)}`);
}

/** Delay every note PUT by `ms` so a test can act inside the round trip. */
async function slowNotePuts(ms) {
  const handler = safeRoute(async (route) => {
    if (route.request().method() === "PUT") await sleep(ms);
    await route.continue();
  });
  await page.route("**/api/notes/*", handler);
  return () => page.unroute("**/api/notes/*", handler);
}

function discussPane() {
  return page.locator('[data-testid="discuss-pane"]');
}

async function setDiscussOpen(open) {
  if (((await discussPane().count()) > 0) === open) return;
  await page.keyboard.press("Meta+j");
  await discussPane().waitFor({ state: open ? "visible" : "detached", timeout: 3000 });
}

async function conflictShown() {
  return (await page.locator('[data-testid="note-conflict-notice"]').count()) > 0;
}

async function blurActive(p = page) {
  await p.evaluate(() => {
    const a = document.activeElement;
    if (a instanceof HTMLElement) a.blur();
  });
}

/** Text of the editor as soon as it is showing note `title`. */
async function firstEditorTextOf(title, timeoutMs) {
  const t0 = Date.now();
  while (Date.now() - t0 < timeoutMs) {
    const heading = page.locator('[data-testid="note-title"]').filter({ hasText: title });
    if ((await heading.count()) > 0 && (await editor().count()) > 0) {
      return editorText();
    }
    await sleep(20);
  }
  throw new Error(`editor for "${title}" never showed`);
}

/** Type " ABC" into `title`, start its save (still in flight when this
 *  returns), run `disrupt`, then type " XYZ" right away — before that
 *  save lands — and check both reach disk without a conflict. */
async function typeAcrossDisruption(title, disrupt) {
  await openNote(title);
  const id = await noteIdByTitle(title);
  const restore = await slowNotePuts(2500);
  try {
    await caretToEnd();
    await page.keyboard.type(" ABC", { delay: 10 });
    // Past the 800 ms autosave debounce: the PUT is now in flight.
    await sleep(900);
    await disrupt();
    // Whatever the editor first shows must already hold the typed text.
    const shown = await firstEditorTextOf(title, 4000);
    assert(shown.includes("seed ABC"), `editor kept typed text — got ${JSON.stringify(shown)}`);
    await caretToEnd();
    await page.keyboard.type(" XYZ", { delay: 10 });
    await blurActive();
    const saved = await waitForServer(
      id,
      (n) => n.body.includes("ABC") && n.body.includes("XYZ"),
      8000,
      "both edits on disk",
    );
    assert(
      /seed ABC XYZ$/.test(saved.body),
      `both edits saved in order — got ${JSON.stringify(saved.body)}`,
    );
    assert(!(await conflictShown()), "no false changed-on-disk conflict notice");
  } finally {
    await restore();
  }
}

async function pasteImage(p = page) {
  await p.evaluate(async (b64) => {
    const target = document.querySelector('[data-testid="markdown-editor"] .cm-content');
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const file = new File([new Blob([bytes], { type: "image/png" })], "pasted.png", {
      type: "image/png",
    });
    const dt = new DataTransfer();
    dt.items.add(file);
    target.dispatchEvent(
      new ClipboardEvent("paste", { clipboardData: dt, bubbles: true, cancelable: true }),
    );
  }, PNG_BASE64);
}

/** Type `/<query>` on a fresh line and accept the first template match. */
async function slashInsert(query, p = page) {
  await caretToEnd(p);
  await p.keyboard.press("Enter");
  await p.keyboard.type("/", { delay: 30 });
  const popup = p.locator(".cm-tooltip-autocomplete").first();
  await popup.waitFor({ state: "visible", timeout: 3000 });
  await p.keyboard.type(query, { delay: 30 });
  // Accept only once the list is filtered down to the template: before
  // that, CodeMirror may still be applying the typed query.
  await p.waitForFunction(
    (q) => {
      const items = document.querySelectorAll(".cm-tooltip-autocomplete li");
      return items.length === 1 && items[0].textContent.includes(q);
    },
    query,
    { timeout: 3000, polling: 50 },
  );
  await sleep(300);
  await p.keyboard.press("Enter");
}

/** A second browser context on the same backend (own clock / platform). */
async function extraPage(contextOptions, initScript) {
  const ctx = await env.browser.newContext({
    viewport: { width: 1400, height: 900 },
    ...contextOptions,
  });
  if (initScript) await ctx.addInitScript(initScript);
  const p = await ctx.newPage();
  const errors = [];
  p.on("console", (m) => {
    if (m.type() === "error") errors.push({ type: "error", text: m.text() });
  });
  p.on("pageerror", (e) => errors.push({ type: "pageerror", text: String(e) }));
  return { ctx, p, errors };
}

try {
  await page.goto(baseURL, { waitUntil: "networkidle" });
  await page.waitForTimeout(500);

  // ---------------- FE1-2 ----------------
  await runTest("FE1-2 ⌘J during a save keeps the text and the next edit saves", async () => {
    try {
      await typeAcrossDisruption("remount-discuss", async () => {
        await page.keyboard.press("Meta+j");
        await discussPane().waitFor({ state: "visible", timeout: 3000 });
      });
    } finally {
      await setDiscussOpen(false);
    }
  });

  await runTest("FE1-2 right-rail toggle during a save keeps the text and the next edit saves", async () => {
    const rail = page.locator('[data-testid="rail-toggle"]');
    const label = await rail.getAttribute("aria-label");
    try {
      await typeAcrossDisruption("remount-rail", () => rail.click());
    } finally {
      if ((await rail.getAttribute("aria-label")) !== label) await rail.click();
    }
  });

  await runTest("FE1-2 crossing 900 px with Discuss open during a save keeps the text", async () => {
    await openNote("remount-width");
    await setDiscussOpen(true);
    try {
      const share = () =>
        discussPane().evaluate((el) => {
          const group = el.closest("[data-panel-group]");
          return el.getBoundingClientRect().width / group.getBoundingClientRect().width;
        });
      const railWidth = () =>
        page
          .locator('[data-panel-id="rail"]')
          .evaluate((el) => Math.round(el.getBoundingClientRect().width));
      const wide = await share();
      assert((await railWidth()) > 200, "rail shown at full width");
      // 600 px also makes the sidebar's px-anchored min size force a
      // resize in the same commit that hides the rail.
      await typeAcrossDisruption("remount-width", async () => {
        await page.setViewportSize({ width: 600, height: 900 });
        await sleep(200);
      });
      // Narrow layout: rail hidden, Discuss takes the larger share.
      const narrow = await share();
      assert(
        wide < 0.45 && narrow > 0.45,
        `Discuss share follows the layout — wide ${wide.toFixed(2)}, narrow ${narrow.toFixed(2)}`,
      );
      assert((await railWidth()) === 0, "rail hidden in the compact layout");
      await page.setViewportSize({ width: 1400, height: 900 });
      await sleep(200);
      assert((await railWidth()) > 200, "rail back when the window widens again");
    } finally {
      await page.setViewportSize({ width: 1400, height: 900 });
      await sleep(200);
      await setDiscussOpen(false);
    }
  });

  await runTest("FE1-2 switching notes away and back during a save keeps the text", async () => {
    await typeAcrossDisruption("remount-tab", async () => {
      await treeRow("tab-other").click();
      await page
        .locator('[data-testid="note-title"]')
        .filter({ hasText: "tab-other" })
        .waitFor({ state: "visible", timeout: 3000 });
      await treeRow("remount-tab").click();
    });
  });

  // ---------------- FE1-3 ----------------
  await runTest("FE1-3 typing in split mode adds no CodeMirror style rules", async () => {
    await openNote("split-typing");
    await page.locator('button[data-mode="split"]').click();
    await caretToEnd();
    // Warm up: the first keystrokes may mount lazily-used styles.
    await page.keyboard.type(" warm", { delay: 15 });
    await sleep(400);
    const measure = () =>
      page.evaluate(() => {
        let rules = 0;
        for (const s of document.styleSheets) {
          try {
            rules += s.cssRules.length;
          } catch {
            // cross-origin sheet
          }
        }
        for (const s of document.adoptedStyleSheets ?? []) rules += s.cssRules.length;
        const ed = document.querySelector('[data-testid="markdown-editor"] .cm-editor');
        const themeClasses = [...(ed?.classList ?? [])].filter((c) => c.startsWith("ͼ"));
        return { rules, themeClasses: themeClasses.length };
      });
    const before = await measure();
    await page.keyboard.type(" split-mode-typing-0123456789-abcdefghij", { delay: 15 });
    await sleep(600);
    const after = await measure();
    assert(
      after.rules === before.rules,
      `CSS rule count stable while typing — before ${before.rules}, after ${after.rules}`,
    );
    assert(
      after.themeClasses === before.themeClasses,
      `editor theme classes stable — before ${before.themeClasses}, after ${after.themeClasses}`,
    );
    await page.locator('button[data-mode="edit"]').click();
  });

  // ---------------- FE1-4 ----------------
  await runTest("FE1-4 an upload finishing after a note switch lands in the saved note", async () => {
    const id = await noteIdByTitle("upload-src");
    const handler = safeRoute(async (route) => {
      await sleep(1500);
      await route.continue();
    });
    await page.route("**/api/attachments", handler);
    try {
      await openNote("upload-src");
      await caretToEnd();
      await pasteImage();
      await page.keyboard.type(" after-image", { delay: 10 });
      await openNote("upload-away");
      const saved = await waitForServer(
        id,
        (n) => n.body.includes("![pasted.png](") && !n.body.includes("knowlet-placeholder"),
        8000,
        "the image link in the saved note",
      );
      assert(
        saved.body.includes(" after-image"),
        `text typed after the paste kept — got ${JSON.stringify(saved.body)}`,
      );
      await openNote("upload-src");
      const shown = await waitForEditor(
        (t) => t.includes("![pasted.png]("),
        3000,
        "the reopened note to show the image link",
      );
      assert(!shown.includes("uploading"), `no placeholder left — got ${JSON.stringify(shown)}`);
    } finally {
      await page.unroute("**/api/attachments", handler);
    }
  });

  await runTest("FE1-4 an upload finishing after the note was reopened lands in the open editor", async () => {
    const id = await noteIdByTitle("upload-src");
    const handler = safeRoute(async (route) => {
      await sleep(2000);
      await route.continue();
    });
    await page.route("**/api/attachments", handler);
    try {
      await openNote("upload-src");
      await caretToEnd();
      await page.keyboard.type(" second", { delay: 10 });
      await pasteImage();
      await openNote("upload-away");
      await openNote("upload-src");
      const shown = await waitForEditor(
        (t) => (t.match(/!\[pasted\.png\]\(/g) ?? []).length === 2,
        6000,
        "the second image link in the reopened editor",
      );
      assert(!shown.includes("uploading"), `no placeholder left — got ${JSON.stringify(shown)}`);
      await caretToEnd();
      await page.keyboard.type(" typed-after", { delay: 10 });
      await blurActive();
      const saved = await waitForServer(
        id,
        (n) =>
          (n.body.match(/!\[pasted\.png\]\(/g) ?? []).length === 2 &&
          n.body.endsWith(" typed-after"),
        6000,
        "the link and the later text on disk",
      );
      assert(!saved.body.includes("knowlet-placeholder"), "no marker on disk");
      assert(!(await conflictShown()), "no conflict notice");
    } finally {
      await page.unroute("**/api/attachments", handler);
    }
  });

  await runTest("FE1-4 a template insert finishing after a note switch lands in the saved note", async () => {
    const id = await noteIdByTitle("tpl-target");
    const tplId = await noteIdByTitle("slowtpl");
    const handler = safeRoute(async (route) => {
      if (route.request().method() === "GET") await sleep(1500);
      await route.continue();
    });
    await page.route(`**/api/notes/${tplId}`, handler);
    try {
      await openNote("tpl-target");
      await slashInsert("slowtpl");
      await openNote("upload-away");
      const saved = await waitForServer(
        id,
        (n) => n.body.includes("SLOW TEMPLATE BODY") && !n.body.includes("inserting template"),
        8000,
        "the template body in the saved note",
      );
      assert(saved.body.startsWith("tpl seed"), `seed kept — got ${JSON.stringify(saved.body)}`);
    } finally {
      await page.unroute(`**/api/notes/${tplId}`, handler);
    }
  });

  // ---------------- FE1-5 ----------------
  await runTest("FE1-5 an IME Enter with keyCode 229 does not commit a title edit", async () => {
    await openNote("ime-title");
    const id = await noteIdByTitle("ime-title");
    await page.locator('[data-testid="note-title"]').click();
    const input = page.locator('[data-testid="title-edit-input"]');
    await input.waitFor({ state: "visible", timeout: 3000 });
    await input.evaluate((el) => {
      el.value = "half-typed";
      el.dispatchEvent(new Event("input", { bubbles: true }));
      // WKWebView: the Enter that ends a composition can arrive with
      // isComposing=false but keyCode 229.
      el.dispatchEvent(
        new KeyboardEvent("keydown", {
          key: "Enter",
          code: "Enter",
          keyCode: 229,
          which: 229,
          bubbles: true,
          cancelable: true,
        }),
      );
    });
    await sleep(500);
    assert(
      (await input.count()) === 1,
      "title input still open after the IME Enter",
    );
    const note = await serverNote(id);
    assert(note.title === "ime-title", `title not committed — got ${JSON.stringify(note.title)}`);
    await page.keyboard.press("Escape");
    await input.waitFor({ state: "detached", timeout: 2000 });
  });

  // ---------------- FE1-8 ----------------
  await runTest("FE1-8 adding the first tag keeps the tag input open", async () => {
    await openNote("untagged");
    const id = await noteIdByTitle("untagged");
    await page.locator('[data-testid="tag-add-button"]').first().click();
    await page.locator('[data-testid="tag-add-input"]').waitFor({ state: "visible", timeout: 2000 });
    await page.keyboard.type("first", { delay: 20 });
    await page.keyboard.press("Enter");
    await sleep(400);
    await page.keyboard.type("second", { delay: 20 });
    await page.keyboard.press("Enter");
    const saved = await waitForServer(
      id,
      (n) => n.tags.length >= 2,
      4000,
      "two tags on disk",
    );
    assert(
      JSON.stringify(saved.tags) === JSON.stringify(["first", "second"]),
      `both tags saved — got ${JSON.stringify(saved.tags)}`,
    );
    await page.keyboard.press("Escape");
  });

  await runTest("FE1-8 adding the first alias keeps the alias input open", async () => {
    await openNote("unaliased");
    const id = await noteIdByTitle("unaliased");
    await page.locator('[data-testid="alias-add-button"]').first().click();
    await page.locator('[data-testid="alias-add-input"]').waitFor({ state: "visible", timeout: 2000 });
    await page.keyboard.type("one", { delay: 20 });
    await page.keyboard.press("Enter");
    await sleep(400);
    await page.keyboard.type("two", { delay: 20 });
    await page.keyboard.press("Enter");
    const saved = await waitForServer(
      id,
      (n) => (n.aliases ?? []).length >= 2,
      4000,
      "two aliases on disk",
    );
    assert(
      JSON.stringify(saved.aliases) === JSON.stringify(["one", "two"]),
      `both aliases saved — got ${JSON.stringify(saved.aliases)}`,
    );
    await page.keyboard.press("Escape");
  });

  // ---------------- FE1-7 ----------------
  await runTest("FE1-7 split-mode scroll sync survives switching notes", async () => {
    const editorScrollMovesPreview = async () => {
      await page.evaluate(() => {
        const cm = document.querySelector('[data-testid="markdown-editor"] .cm-scroller');
        const pv = document.querySelector('[data-testid="markdown-preview"]');
        cm.scrollTop = 0;
        pv.scrollTop = 0;
      });
      await sleep(200);
      await page.evaluate(() => {
        const cm = document.querySelector('[data-testid="markdown-editor"] .cm-scroller');
        cm.dispatchEvent(new WheelEvent("wheel", { bubbles: true }));
        cm.scrollTop = 600;
        cm.dispatchEvent(new Event("scroll", { bubbles: true }));
      });
      await sleep(300);
      return page.evaluate(
        () => document.querySelector('[data-testid="markdown-preview"]').scrollTop,
      );
    };
    await openNote("longB");
    await openNote("longA");
    await page.locator('button[data-mode="split"]').click();
    await sleep(400);
    const first = await editorScrollMovesPreview();
    assert(first > 50, `sync works on the first note — preview scrollTop ${first}`);
    await openNote("longB");
    await sleep(400);
    const second = await editorScrollMovesPreview();
    assert(second > 50, `sync still works after switching notes — preview scrollTop ${second}`);
    await page.locator('button[data-mode="edit"]').click();
  });

  // ---------------- FE1-11 ----------------
  await runTest("FE1-11 failed tree rename / move / delete show the server error", async () => {
    const treeError = page.locator('[data-testid="file-tree-error"]');
    const failWith = (detail) =>
      safeRoute((route) =>
        route.fulfill({
          status: 500,
          contentType: "application/json",
          body: JSON.stringify({ detail }),
        }),
      );

    // Folder rename.
    const renameFail = failWith("rename refused by disk");
    await page.route("**/api/folders", renameFail);
    try {
      await treeRow("fail-dst").click({ button: "right" });
      await page.getByRole("menuitem", { name: "Rename" }).click();
      const input = page.locator('input[data-rename-input="true"]');
      await input.waitFor({ state: "visible", timeout: 3000 });
      await input.fill("fail-dst-renamed");
      await page.keyboard.press("Enter");
      await treeError.waitFor({ state: "visible", timeout: 3000 });
      const text = await treeError.textContent();
      assert(text.includes("rename refused by disk"), `rename error shown — got ${JSON.stringify(text)}`);
      await treeRow("fail-dst").waitFor({ state: "visible", timeout: 3000 });
    } finally {
      await page.unroute("**/api/folders", renameFail);
    }
    await page.locator('[data-testid="file-tree-error-dismiss"]').click();
    await treeError.waitFor({ state: "detached", timeout: 2000 });

    // Note move (drag into a folder).
    const moveFail = failWith("move refused by disk");
    await page.route("**/api/notes/*/move", moveFail);
    try {
      await treeRow("fail-note").dragTo(treeRow("fail-dst"));
      await treeError.waitFor({ state: "visible", timeout: 3000 });
      const text = await treeError.textContent();
      assert(text.includes("move refused by disk"), `move error shown — got ${JSON.stringify(text)}`);
    } finally {
      await page.unroute("**/api/notes/*/move", moveFail);
    }

    // Note delete.
    const deleteFail = failWith("delete refused by disk");
    const onlyDelete = safeRoute(async (route) => {
      if (route.request().method() === "DELETE") await deleteFail(route);
      else await route.continue();
    });
    await page.route("**/api/notes/*", onlyDelete);
    try {
      await treeRow("fail-note").click({ button: "right" });
      await page.getByRole("menuitem", { name: "Delete" }).click();
      const dialog = page.locator('[data-testid="file-tree-delete-confirm"]');
      await dialog.getByRole("button", { name: "Move to trash" }).click();
      await page
        .locator('[data-testid="file-tree-error"]')
        .filter({ hasText: "delete refused by disk" })
        .waitFor({ state: "visible", timeout: 3000 });
      await treeRow("fail-note").waitFor({ state: "visible", timeout: 3000 });
    } finally {
      await page.unroute("**/api/notes/*", onlyDelete);
    }
    await page.locator('[data-testid="file-tree-error-dismiss"]').click();
  });

  // ---------------- FE1-6 ----------------
  await runTest("FE1-6 a top-level drop in the Templates tab stays inside _templates", async () => {
    await page.locator('[data-testid="activity-bar-templates"]').click();
    await treeRow("tplNested").waitFor({ state: "visible", timeout: 3000 });
    await treeRow("tplNested").dragTo(treeRow("tplRoot"));
    await sleep(1000);
    const { tree } = await flatTree();
    const atVaultRoot = tree.notes.some((n) => n.title === "tplNested");
    const tpl = tree.folders.find((f) => f.name === "_templates");
    const inTemplates = (tpl?.notes ?? []).some((n) => n.title === "tplNested");
    assert(!atVaultRoot, "template not moved to the vault root");
    assert(
      inTemplates,
      `template moved to the top of _templates — _templates has ${JSON.stringify(
        (tpl?.notes ?? []).map((n) => n.title),
      )}`,
    );
    await treeRow("tplNested").waitFor({ state: "visible", timeout: 3000 });
    await page.locator('[data-testid="activity-bar-notes"]').click();
  });

  // ---------------- FE1-9 ----------------
  await runTest("FE1-9 `/` template insert fills {{date}} with the local date", async () => {
    // 23:30 UTC on Dec 14 is already Dec 15 in UTC+8.
    const { ctx, p, errors } = await extraPage({ timezoneId: "Asia/Shanghai" });
    try {
      // install(), not setFixedTime(): CodeMirror's completion accept
      // waits for time to pass after the popup opens.
      await p.clock.install({ time: new Date("2026-12-14T23:30:00Z") });
      await p.goto(baseURL, { waitUntil: "networkidle" });
      await openNote("date-target", p);
      await slashInsert("datetpl", p);
      const text = await waitForEditor(
        (t) => /date=\d{4}-\d{2}-\d{2}/.test(t),
        4000,
        "the template insert",
        p,
      );
      assert(text.includes("date=2026-12-15"), `local date inserted — got ${JSON.stringify(text)}`);
      assert(errors.length === 0, `console clean — ${JSON.stringify(errors)}`);
    } finally {
      await ctx.close();
    }
  });

  // ---------------- FE1-10 ----------------
  await runTest("FE1-10 on macOS Ctrl+N / Ctrl+P stay editor line navigation", async () => {
    const { ctx, p, errors } = await extraPage({}, () => {
      Object.defineProperty(Navigator.prototype, "platform", {
        get: () => "MacIntel",
        configurable: true,
      });
    });
    try {
      await p.goto(baseURL, { waitUntil: "networkidle" });
      await openNote("emacs-keys", p);
      await p.locator('[data-testid="markdown-editor"] .cm-line').first().click();
      await p.keyboard.press("Home");
      await p.keyboard.press("Control+n");
      await sleep(300);
      assert(
        (await p.locator('[data-testid="new-document-dialog"]').count()) === 0,
        "Ctrl+N did not open the New Document dialog",
      );
      await p.keyboard.type("X");
      await p.keyboard.press("Control+p");
      await sleep(300);
      assert(
        !(await p.locator('[data-testid="palette-input"]').isVisible().catch(() => false)),
        "Ctrl+P did not open the palette",
      );
      await p.keyboard.type("Y");
      const lines = await p
        .locator('[data-testid="markdown-editor"] .cm-line')
        .evaluateAll((els) => els.map((e) => e.textContent));
      assert(
        // Ctrl+P keeps the pixel column, so Y lands a glyph or two in.
        /^l\w*Y/.test(lines[0]) && lines[1] === "Xline two",
        `Ctrl+N / Ctrl+P moved the caret by a line — got ${JSON.stringify(lines)}`,
      );
      // ⌘N is still the New Document shortcut.
      await p.keyboard.down("Meta");
      await p.keyboard.press("n");
      await p.keyboard.up("Meta");
      await p
        .locator('[data-testid="new-document-dialog"]')
        .waitFor({ state: "visible", timeout: 2000 });
      await p.keyboard.press("Escape");
      assert(errors.length === 0, `console clean — ${JSON.stringify(errors)}`);
    } finally {
      await ctx.close();
    }
  });

  await runTest("console is clean", async () => {
    // FE1-11 provokes failed requests on purpose.
    assertConsoleClean(env, {
      allowMessages: [/status of 500/],
    });
  });
} finally {
  await teardown();
  exitAfter();
}
