/**
 * Digest review regressions (2026-12 audit), against the real backend
 * with seeded Raw Info items and drafts:
 *
 *   - a draft generated for one item is never shown (or committable) in
 *     the review of another item that is open when the AI call returns;
 *     it is still waiting when the user goes back to its own item
 *   - a pending AI draft diff saved on the server comes back with the
 *     item, so Commit is blocked until the diff is accepted / rejected
 *   - failed review actions show the server's reason, not a generic line
 *   - the commit-folder dialog stays inside the window with many folders
 *   - closing the review while the AI is replying aborts the request and
 *     does not keep the half-written reply as history
 */

import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";

import {
  assert,
  assertConsoleClean,
  exitAfter,
  runTest,
  setupTestEnv,
} from "./_fixture.mjs";

const folders = [];
for (let i = 0; i < 12; i++) folders.push(`area${i}`, `area${i}/sub`);

const env = await setupTestEnv({ notes: [], folders, language: "en" });
const { page, baseURL, vaultDir, teardown } = env;

const iso = (msAgo = 0) =>
  new Date(Date.now() - msAgo).toISOString().replace(/\.\d{3}Z$/, "Z");

const ALPHA = "01C6GUARDALPHAAAAAAAAAAAA";
const BETA = "01C6GUARDBETABBBBBBBBBBBB";
const GAMMA = "01C6GUARDGAMMACCCCCCCCCCC";
const DELTA = "01C6GUARDDELTADDDDDDDDDDD";
const EPS = "01C6GUARDEPSEEEEEEEEEEEEE";
const DRAFT_ALPHA = "01C8GUARDDRAFTALPHAAAAAA";
const DRAFT_BETA = "01C8GUARDDRAFTBETABBBBBB";
const DRAFT_GAMMA = "01C8GUARDDRAFTGAMMACCCCC";
const DRAFT_DELTA = "01C8GUARDDRAFTDELTADDDDD";

const itemsDir = join(vaultDir, ".knowlet", "digest", "items");
const draftsDir = join(vaultDir, "drafts");
mkdirSync(itemsDir, { recursive: true });
mkdirSync(draftsDir, { recursive: true });

function rawInfo(id, title, minutesAgo, extra = {}) {
  return {
    schema_version: 1,
    id,
    source_id: "01C6SRCGUARD",
    source_name: "Guard Feed",
    source_kind: "rss",
    item_key: `rss:${id}`,
    title,
    url: `https://example.com/${id}`,
    published_at: null,
    fetched_at: iso(minutesAgo * 60_000),
    summary: `${title} summary.`,
    key_points: ["one"],
    why_it_matters: "Regression coverage.",
    suggested_tags: [],
    confidence: "medium",
    content_excerpt: "Excerpt.",
    status: "unprocessed",
    note_draft_id: null,
    note_id: null,
    ...extra,
  };
}

function writeItem(item) {
  writeFileSync(join(itemsDir, `${item.id}.json`), JSON.stringify(item, null, 2) + "\n");
}

function writeDraft({ id, title, body, folder, pendingBase, pendingBody }) {
  const lines = [
    "---",
    "schema_version: 1",
    `id: ${id}`,
    `title: ${JSON.stringify(title)}`,
    "tags: []",
    "kind: reference",
    `created_at: '${iso()}'`,
    `updated_at: '${iso()}'`,
    "status: draft",
  ];
  if (folder !== undefined) lines.push(`folder: ${JSON.stringify(folder)}`);
  if (pendingBody !== undefined) {
    lines.push(`pending_diff_base: ${JSON.stringify(pendingBase)}`);
    lines.push(`pending_diff_body: ${JSON.stringify(pendingBody)}`);
  }
  lines.push("---", "", body, "");
  writeFileSync(join(draftsDir, `${id}-draft.md`), lines.join("\n"));
}

const items = {
  [ALPHA]: rawInfo(ALPHA, "Item Alpha", 1),
  [BETA]: rawInfo(BETA, "Item Beta", 2),
  [GAMMA]: rawInfo(GAMMA, "Item Gamma", 3, { status: "drafted", note_draft_id: DRAFT_GAMMA }),
  [DELTA]: rawInfo(DELTA, "Item Delta", 4, { status: "drafted", note_draft_id: DRAFT_DELTA }),
  [EPS]: rawInfo(EPS, "Item Epsilon", 5),
};
Object.values(items).forEach(writeItem);
writeDraft({
  id: DRAFT_GAMMA,
  title: "Draft of Item Gamma",
  body: "Gamma body v1.",
  folder: "area1",
  pendingBase: "Gamma body v1.",
  pendingBody: "Gamma body v2 from the AI.",
});
writeDraft({
  id: DRAFT_DELTA,
  title: "Draft of Item Delta",
  body: "Delta body.",
  folder: "area5/sub",
});

// Draft generation is an LLM call: answer it here, slowly, and persist
// the result the way the backend would so later reads stay consistent.
const DRAFT_IDS = { [ALPHA]: DRAFT_ALPHA, [BETA]: DRAFT_BETA };
await page.route("**/api/digest/items/*/draft", async (route) => {
  const id = Object.keys(DRAFT_IDS).find((k) => route.request().url().includes(k));
  await new Promise((r) => setTimeout(r, 1500));
  const draftId = DRAFT_IDS[id];
  const title = `Draft of ${items[id].title}`;
  writeDraft({ id: draftId, title, body: `Body of ${items[id].title}.`, folder: "" });
  items[id] = { ...items[id], status: "drafted", note_draft_id: draftId };
  writeItem(items[id]);
  try {
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        raw_info: items[id],
        draft: {
          id: draftId,
          title,
          body: `Body of ${items[id].title}.`,
          source: items[id].url,
          tags: [],
          kind: "reference",
          folder: "",
          task_id: null,
          created_at: iso(),
          updated_at: iso(),
          age_days: 0,
          is_stale: false,
          is_warn_age: false,
        },
        rationale: "r",
      }),
    });
  } catch {
    // page closed mid-delay
  }
});

// The Raw Info chat streams from the LLM. Replace fetch for that URL
// with a stream that sends one chunk and then waits (mode "hold") or
// finishes (mode "done"); record request bodies and aborts.
await page.addInitScript(() => {
  const realFetch = window.fetch.bind(window);
  window.__rawInfoChat = { mode: "hold", bodies: [], aborted: 0 };
  window.fetch = (input, init = {}) => {
    const url = typeof input === "string" ? input : input.url;
    if (!url.includes("/api/chat/raw-info/")) return realFetch(input, init);
    const state = window.__rawInfoChat;
    state.bodies.push(JSON.parse(init.body));
    const enc = new TextEncoder();
    const chunk = (ev) => enc.encode(`data: ${JSON.stringify(ev)}\n\n`);
    const body = new ReadableStream({
      start(controller) {
        if (state.mode === "done") {
          controller.enqueue(chunk({ type: "reply_chunk", text: "Complete answer." }));
          controller.enqueue(chunk({ type: "turn_done", final_text: "Complete answer." }));
          controller.close();
          return;
        }
        controller.enqueue(chunk({ type: "reply_chunk", text: "Partial ans" }));
        init.signal?.addEventListener("abort", () => {
          state.aborted += 1;
          controller.error(new DOMException("aborted", "AbortError"));
        });
      },
    });
    return Promise.resolve(
      new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } }),
    );
  };
});

page.setDefaultTimeout(5000);

async function openDigest() {
  await page.goto(baseURL, { waitUntil: "networkidle" });
  await page.locator('[data-testid="header-digest-button"]').click();
  await page.locator('[data-testid="digest-focus-mode"]').waitFor({ state: "visible" });
}

async function reviewFrom(id) {
  await page.locator(`[data-testid="digest-card-review-${id}"]`).click();
  await page.locator('[data-testid="digest-review-workspace"]').waitFor({ state: "visible" });
}

async function closeReview() {
  await page.locator('[data-testid="digest-review-close"]').first().click();
  await page.locator('[data-testid="digest-review-workspace"]').waitFor({ state: "detached" });
}

const currentTitle = () =>
  page.locator('[data-testid="digest-review-current-title"]').textContent();

async function commitThroughDialog() {
  await page.locator('[data-testid="digest-draft-commit"]:not([disabled])').click();
  await page.locator('[data-testid="digest-folder-dialog"]').waitFor({ state: "visible" });
  await page.waitForTimeout(300); // open animation
}

try {
  await runTest("a draft that returns after leaving its item stays with that item", async () => {
    await openDigest();
    await reviewFrom(ALPHA);
    assert((await currentTitle()).includes("Item Alpha"), "review starts at Alpha");
    await page.locator('[data-testid="digest-settle-draft"]').click();
    await page.waitForTimeout(150);
    await page.locator('[data-testid="digest-review-next"]').click();
    assert((await currentTitle()).includes("Item Beta"), "next moves to Beta");
    // Alpha's draft lands while Beta is open.
    await page.waitForTimeout(2000);
    assert((await currentTitle()).includes("Item Beta"), "still reviewing Beta");
    const draftTitles = await page.locator('[data-testid="digest-draft-title"]').allTextContents();
    assert(
      !draftTitles.some((s) => s.includes("Alpha")),
      `Alpha's draft must not appear in Beta's review, got ${JSON.stringify(draftTitles)}`,
    );
    assert(
      (await page.locator('[data-testid="digest-review-stage-tab-raw"]').getAttribute("aria-selected")) === "true",
      "Beta stays on its Raw Info tab",
    );
    assert(
      await page.locator('[data-testid="digest-draft-commit"]').isDisabled(),
      "Beta has no draft, so Commit stays disabled",
    );
    assert(
      await page.locator('[data-testid="digest-settle-draft"]').isEnabled(),
      "Beta can still ask for its own draft",
    );

    await page.locator('[data-testid="digest-review-prev"]').click();
    assert((await currentTitle()).includes("Item Alpha"), "prev returns to Alpha");
    await page
      .locator('[data-testid="digest-draft-title"]')
      .filter({ hasText: "Draft of Item Alpha" })
      .waitFor({ state: "visible" });
    await closeReview();
  });

  await runTest("a pending AI diff saved on the server comes back with its item", async () => {
    await openDigest();
    await reviewFrom(GAMMA);
    assert((await currentTitle()).includes("Item Gamma"), "review starts at Gamma");
    await page.locator('[data-testid="digest-draft-diff-panel"]').waitFor({ state: "visible" });
    assert(
      await page.locator('[data-testid="digest-draft-commit"]').isDisabled(),
      "Commit is blocked while the diff is pending",
    );
    await page.locator('[data-testid="digest-draft-commit-tooltip-trigger"]').hover();
    await page
      .locator('[data-testid="digest-draft-commit-tooltip"]')
      .filter({ hasText: "Accept or reject the pending diff first." })
      .waitFor({ state: "visible" });

    // Accepting it on the real backend clears the server-side diff.
    await page.locator('[data-testid="diff-apply"]').click();
    await page.locator('[data-testid="digest-draft-diff-panel"]').waitFor({ state: "detached" });
    await page.locator('[data-testid="digest-draft-commit"]:not([disabled])').waitFor();
    const draft = await (await fetch(`${baseURL}/api/drafts/${DRAFT_GAMMA}`)).json();
    assert(draft.body.includes("Gamma body v2"), `accepted body saved, got ${JSON.stringify(draft.body)}`);
    assert(draft.pending_diff_body == null, "pending diff cleared on the server");
    await closeReview();
  });

  await runTest("commit-folder dialog keeps the confirm button on screen", async () => {
    await openDigest();
    await reviewFrom(DELTA);
    await page.locator('[data-testid="digest-draft-title"]').filter({ hasText: "Draft of Item Delta" }).waitFor();
    for (const height of [900, 600]) {
      await page.setViewportSize({ width: 1400, height });
      await commitThroughDialog();
      const m = await page.evaluate(() => {
        const d = document.querySelector('[data-testid="digest-folder-dialog"]').getBoundingClientRect();
        const c = document.querySelector('[data-testid="digest-folder-confirm"]').getBoundingClientRect();
        const hit = document.elementFromPoint(c.left + c.width / 2, c.top + c.height / 2);
        return {
          vh: innerHeight,
          top: Math.round(d.top),
          bottom: Math.round(d.bottom),
          hit: !!hit?.closest('[data-testid="digest-folder-confirm"]'),
        };
      });
      assert(
        m.top >= 0 && m.bottom <= m.vh,
        `dialog must fit the ${height}px window, got ${JSON.stringify(m)}`,
      );
      assert(m.hit, `confirm button must be clickable at ${height}px, got ${JSON.stringify(m)}`);
      await page.locator('[data-testid="digest-folder-cancel"]').click();
      await page.locator('[data-testid="digest-folder-dialog"]').waitFor({ state: "detached" });
    }
    await page.setViewportSize({ width: 1400, height: 900 });
  });

  await runTest("a failed commit shows the server's reason", async () => {
    await openDigest();
    await reviewFrom(DELTA);
    await page.locator('[data-testid="digest-draft-title"]').filter({ hasText: "Draft of Item Delta" }).waitFor();
    await page.route(`**/api/drafts/${DRAFT_DELTA}/commit`, (route) =>
      route.fulfill({
        status: 400,
        contentType: "application/json",
        body: JSON.stringify({ detail: "E2E: the target folder is locked" }),
      }),
    );
    await commitThroughDialog();
    await page.locator('[data-testid="digest-folder-confirm"]').click();
    await page
      .locator('[data-testid="digest-review-workspace"]')
      .getByText("E2E: the target folder is locked")
      .waitFor({ state: "visible" });
    await page.unroute(`**/api/drafts/${DRAFT_DELTA}/commit`);

    // Retry goes through to the real backend, into the recommended folder.
    await commitThroughDialog();
    await page.locator('[data-testid="digest-folder-confirm"]').click();
    // The first note this backend indexes loads the retrieval stack,
    // which can take a while on a busy machine.
    await page
      .locator('[data-testid="digest-draft-committed"]')
      .waitFor({ state: "visible", timeout: 60_000 });
    const tree = await (await fetch(`${baseURL}/api/tree`)).json();
    const area5 = tree.folders.find((f) => f.name === "area5");
    const sub = area5?.folders.find((f) => f.name === "sub");
    assert(
      sub?.notes.some((n) => n.title === "Draft of Item Delta"),
      "committed note lands in area5/sub",
    );
    await page.waitForTimeout(1200); // review transition
    await closeReview();
  });

  await runTest("closing the review mid-reply aborts it and drops the partial reply", async () => {
    await openDigest();
    await reviewFrom(EPS);
    await page.locator('[data-testid="digest-review-chat-input"]').fill("First question?");
    await page.locator('[data-testid="digest-review-chat-send"]').click();
    await page.locator('[data-testid="digest-review-answer"]').filter({ hasText: "Partial ans" }).waitFor();
    await closeReview();
    await page.waitForTimeout(300);

    const aborted = await page.evaluate(() => window.__rawInfoChat.aborted);
    assert(aborted === 1, `closing must abort the stream, aborted=${aborted}`);
    const stored = await page.evaluate(
      (id) => JSON.parse(localStorage.getItem(`knowlet.digest.raw-info.${id}`) ?? "[]"),
      EPS,
    );
    assert(
      stored.length > 0 && stored[stored.length - 1].role === "user",
      `stored chat must end at the question, got ${JSON.stringify(stored)}`,
    );
    assert(
      !stored.some((m) => m.content.includes("Partial")),
      `partial reply must not be stored, got ${JSON.stringify(stored)}`,
    );

    // Back in the review: the question is there, the next turn's history
    // carries no half-written reply.
    await page.evaluate(() => {
      window.__rawInfoChat.mode = "done";
    });
    await reviewFrom(EPS);
    await page.locator('[data-testid="digest-review-message-user"]').filter({ hasText: "First question?" }).waitFor();
    await page.locator('[data-testid="digest-review-chat-input"]').fill("Second question?");
    await page.locator('[data-testid="digest-review-chat-send"]').click();
    await page.locator('[data-testid="digest-review-answer"]').filter({ hasText: "Complete answer." }).waitFor();
    const history = await page.evaluate(() => window.__rawInfoChat.bodies.at(-1).history);
    assert(
      !history.some((m) => m.content.includes("Partial")),
      `history must not carry the interrupted reply, got ${JSON.stringify(history)}`,
    );
    await closeReview();
  });

  await runTest("console clean", async () => {
    assertConsoleClean(env, {
      // The mocked failed commit.
      allowMessages: ["400 (Bad Request)"],
    });
  });

  await teardown();
  exitAfter();
} catch (e) {
  console.error("digest-review-guards e2e failed:", e);
  console.error(env.backendLog().slice(-3000));
  await teardown();
  exitAfter(1);
}
