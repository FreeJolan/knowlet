/**
 * The Tags tab tree fills the rail below its header and follows window
 * resizes, so every tag stays reachable.
 *
 * Regression: the size observer was attached once on mount, while the
 * loading placeholder (not the tree) was rendered, so it never attached
 * and the tree stayed at its 240×600 default — on a short window the
 * bottom tags were cut off. It also measured the header with the tree.
 */

import { assert, assertConsoleClean, exitAfter, runTest, setupTestEnv } from "./_fixture.mjs";

const notes = [];
for (let i = 0; i < 40; i++) {
  notes.push({ title: `n${i}`, body: "x", tags: [`tag${String(i).padStart(2, "0")}`] });
}
const env = await setupTestEnv({ notes, language: "en" });
const { page, baseURL, teardown } = env;

/** The tree's scroll viewport (react-arborist's virtual list) vs. the
 *  rail area under the Tags header. The outer tree box can be shrunk by
 *  flex layout while the list inside keeps its own height, so measure
 *  the element that actually scrolls. */
const measure = () =>
  page.evaluate(() => {
    const tree = document.querySelector('[role="tree"]');
    const scroller = [tree, ...tree.querySelectorAll("*")].find((el) =>
      ["auto", "scroll"].includes(getComputedStyle(el).overflowY),
    );
    const heading = document.querySelector('[data-testid="tag-browser-heading"]');
    const header = heading.parentElement;
    const panel = header.parentElement;
    const t = scroller.getBoundingClientRect();
    const h = header.getBoundingClientRect();
    const p = panel.getBoundingClientRect();
    return {
      treeTop: Math.round(t.top),
      treeBottom: Math.round(t.bottom),
      treeWidth: Math.round(t.width),
      headerBottom: Math.round(h.bottom),
      panelBottom: Math.round(p.bottom),
      panelWidth: Math.round(p.width),
    };
  });

try {
  await page.setViewportSize({ width: 1400, height: 500 });
  await page.goto(baseURL, { waitUntil: "networkidle" });
  // First paint of the tab is the loading state.
  await page.route("**/api/tags/all-with-notes", async (route) => {
    await new Promise((r) => setTimeout(r, 400));
    await route.continue();
  });
  await page.locator('[data-testid="activity-bar-tags"]').click();
  await page.locator('[data-testid="tag-row"]').first().waitFor({ state: "visible", timeout: 5000 });
  await page.waitForTimeout(300);

  await runTest("tag tree fills the rail below the header", async () => {
    const m = await measure();
    assert(
      Math.abs(m.treeBottom - m.panelBottom) <= 1 && m.treeTop >= m.headerBottom - 1,
      `tree must span header bottom → panel bottom, got ${JSON.stringify(m)}`,
    );
    assert(
      Math.abs(m.treeWidth - m.panelWidth) <= 1,
      `tree must be as wide as the rail, got ${JSON.stringify(m)}`,
    );
  });

  await runTest("the last tag can be scrolled to and clicked", async () => {
    // Rows outside the virtual list's viewport aren't rendered: scroll
    // the list itself to its end.
    await page.evaluate(() => {
      const tree = document.querySelector('[role="tree"]');
      const scroller = [tree, ...tree.querySelectorAll("*")].find((el) =>
        ["auto", "scroll"].includes(getComputedStyle(el).overflowY),
      );
      scroller.scrollTop = scroller.scrollHeight;
    });
    const last = page.locator('[data-testid="tag-row"][data-tag="tag39"]');
    await last.waitFor({ state: "attached", timeout: 3000 });
    await page.waitForTimeout(300); // let the list settle after the scroll
    const box = await last.boundingBox();
    const inView = await page.evaluate(
      ({ x, y }) => {
        const hit = document.elementFromPoint(x, y);
        return !!hit?.closest('[data-tag="tag39"]');
      },
      { x: box.x + 20, y: box.y + box.height / 2 },
    );
    assert(inView, `tag39 must be visible and hit-testable, got box=${JSON.stringify(box)}`);
    await last.click();
    await page.locator('[data-testid="tag-note-row"]').filter({ hasText: "n39" }).waitFor({ state: "visible" });
  });

  await runTest("tree follows a window resize", async () => {
    await page.setViewportSize({ width: 1400, height: 850 });
    await page.waitForTimeout(300);
    const m = await measure();
    assert(
      Math.abs(m.treeBottom - m.panelBottom) <= 1,
      `tree must grow with the window, got ${JSON.stringify(m)}`,
    );
  });

  await runTest("console clean", async () => {
    assertConsoleClean(env);
  });

  await teardown();
  exitAfter();
} catch (e) {
  console.error("tag-browser-size e2e failed:", e);
  await teardown();
  exitAfter(1);
}
