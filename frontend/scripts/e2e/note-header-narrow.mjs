// E2E: the note header in a narrow editor column.
//
// The header row put the title and the toolbar (kind chip, save state,
// star, sync badge, view toggle) side by side without wrapping. When the
// editor column was narrow (a small window, or a sidebar / right rail
// dragged wider) the toolbar kept its ~280 px and squeezed the title and
// the kind chip to a few characters per line. The side panels scale with
// the window, so narrow viewports stand in for a narrow column here.

import { assert, exitAfter, runTest, setupTestEnv } from "./_fixture.mjs";

const WIDTHS = [1024, 980, 720, 640];

async function runLanguage(language) {
  const env = await setupTestEnv({
    notes: [{ title: "link test", body: "narrow window title" }],
    language,
  });
  const { page, baseURL, teardown } = env;
  try {
    await page.goto(baseURL, { waitUntil: "networkidle" });
    await page.waitForTimeout(500);
    await page.locator(".group").filter({ hasText: /^link test$/ }).first().click();
    const title = page.locator('[data-testid="note-title"]');
    await title.waitFor({ state: "visible", timeout: 5000 });

    for (const width of WIDTHS) {
      await runTest(`[${language}] header fits at a ${width} px viewport`, async () => {
        await page.setViewportSize({ width, height: 720 });
        await page.waitForTimeout(250);
        const m = await page.evaluate(() => {
          const lines = (el) => {
            const r = el.getBoundingClientRect();
            return Math.round(r.height / parseFloat(getComputedStyle(el).lineHeight));
          };
          const h1 = document.querySelector('[data-testid="note-title"]');
          const chip = document.querySelector('[data-testid^="kind-chip-"]');
          const toggle = document.querySelector('[data-testid="view-mode-toggle"]');
          const t = toggle.getBoundingClientRect();
          const at = document.elementFromPoint(t.left + t.width / 2, t.top + t.height / 2);
          return {
            titleLines: lines(h1),
            titleWidth: Math.round(h1.getBoundingClientRect().width),
            chipHeight: chip ? Math.round(chip.getBoundingClientRect().height) : null,
            chipText: chip?.textContent ?? null,
            toggleHit: toggle.contains(at),
          };
        });
        assert(m.titleLines === 1, `"link test" fits on one line — ${JSON.stringify(m)}`);
        assert(
          m.chipHeight === null || m.chipHeight < 40,
          `kind chip stays on one line — ${JSON.stringify(m)}`,
        );
        assert(m.toggleHit, `view toggle stays visible and clickable — ${JSON.stringify(m)}`);
      });
    }

    await runTest(`[${language}] no console errors`, () => {
      assert(env.errors.length === 0, JSON.stringify(env.errors));
    });
  } finally {
    await teardown();
  }
}

await runLanguage("en");
await runLanguage("zh");
exitAfter();
