// E2E: the Discuss pane, its tool trace and the diff review follow the UI
// language (FE2-6). In English none of their text or accessible labels may
// contain CJK; in Chinese the original wording must still be there.
//
// Every surface is driven with stubbed streams whose data is plain ASCII,
// so any CJK that shows up in the English run is hard-coded UI text.

import {
  assert,
  assertConsoleClean,
  exitAfter,
  runTest,
  setupTestEnv,
} from "./_fixture.mjs";

// CJK punctuation, ideographs (incl. extension A) and full-width forms.
const CJK = /[　-〿㐀-䶿一-鿿＀-￯]/;
const NOTE_TITLE = "Retrieval Basics";
const NOTE_BODY = "Retrieval finds chunks, then the model answers.";

function sse(events) {
  return events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join("");
}

/** Every text node plus the aria-label / title / placeholder strings under
 *  `locator` (closed <details> included). The suggestion chips' title is
 *  the prompt they send, which follows the UI language too. */
async function surfaceStrings(locator) {
  return locator.evaluate((root) => {
    const out = [];
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const text = node.nodeValue?.trim();
      if (text) out.push(text);
    }
    for (const el of [root, ...root.querySelectorAll("*")]) {
      for (const attr of ["aria-label", "title", "placeholder"]) {
        const value = el.getAttribute(attr);
        if (value) out.push(`[${attr}] ${value}`);
      }
    }
    return out;
  });
}

function checkSurface(language, name, strings, zhMarkers) {
  if (language === "en") {
    const offending = strings.filter((s) => CJK.test(s));
    assert(
      offending.length === 0,
      `${name}: English UI shows CJK text:\n    ${offending.join("\n    ")}`,
    );
    return;
  }
  const joined = strings.join("\n");
  const missing = zhMarkers.filter((marker) => !joined.includes(marker));
  assert(
    missing.length === 0,
    `${name}: Chinese UI is missing ${JSON.stringify(missing)}; got:\n    ${strings.join("\n    ")}`,
  );
}

async function runLanguage(language) {
  const env = await setupTestEnv({
    notes: [{ title: NOTE_TITLE, body: NOTE_BODY }],
    folders: [],
    language,
  });
  const { page, baseURL, teardown } = env;
  const pane = page.locator('[data-testid="discuss-pane"]');
  const input = page.locator('[data-testid="discuss-input"]');

  try {
    await page.goto(baseURL, { waitUntil: "networkidle" });
    await page.waitForTimeout(500);
    await page.locator(".group").filter({ hasText: NOTE_TITLE }).first().click();
    await page.locator('[data-testid="note-view"], .cm-editor').first().waitFor({
      state: "visible",
      timeout: 10000,
    });

    await runTest(`[${language}] header discuss + reflect buttons`, async () => {
      const strings = [
        ...(await surfaceStrings(page.locator('[data-testid="header-discuss-button"]'))),
        ...(await surfaceStrings(page.locator('[data-testid="header-reflect-button"]'))),
      ];
      checkSurface(language, "header buttons", strings, ["对谈", "今日反思"]);
    });

    await runTest(`[${language}] empty discuss pane`, async () => {
      await page.locator('[data-testid="header-discuss-button"]').click();
      await pane.waitFor({ state: "visible", timeout: 5000 });
      await page
        .locator('[data-testid="discuss-suggestion-check"]')
        .waitFor({ state: "visible", timeout: 5000 });
      checkSurface(language, "empty pane", await surfaceStrings(pane), [
        "对谈",
        "就这篇笔记问点什么",
        "看看笔记是否有错漏",
        "提出一版更清晰的改写",
        "聊聊这篇",
        "发送",
        "重置对话",
        "关闭对谈",
        "调整输入框高度",
        "打开长文本输入",
      ]);
    });

    await runTest(`[${language}] long-form input dialog`, async () => {
      await page.locator('[data-testid="discuss-longform-open"]').click();
      const dialog = page.locator('[data-testid="discuss-longform-dialog"]');
      await dialog.waitFor({ state: "visible", timeout: 3000 });
      try {
        checkSurface(language, "long-form dialog", await surfaceStrings(dialog), [
          "长文本",
          "关闭长文本输入",
        ]);
      } finally {
        await page.locator('[data-testid="discuss-longform-input"]').press("Escape");
        await dialog.waitFor({ state: "detached", timeout: 3000 });
      }
    });

    await runTest(`[${language}] generating indicator + stop button`, async () => {
      await page.route("**/api/chat/note/*/stream", async (route) => {
        await new Promise((r) => setTimeout(r, 1500));
        await route
          .fulfill({
            status: 200,
            contentType: "text/event-stream",
            body: sse([
              { type: "reply_chunk", text: "SLOW_REPLY_DONE" },
              { type: "turn_done", final_text: "SLOW_REPLY_DONE" },
            ]),
          })
          .catch(() => {});
      });
      const answer = page
        .locator('[data-testid="discuss-answer"]')
        .filter({ hasText: "SLOW_REPLY_DONE" });
      try {
        await input.fill("take your time");
        await page.locator('[data-testid="discuss-send"]').click();
        await page
          .locator('[data-testid="discuss-generating"]')
          .waitFor({ state: "visible", timeout: 1000 });
        await page
          .locator('[data-testid="discuss-stop"]')
          .waitFor({ state: "visible", timeout: 1000 });
        checkSurface(language, "streaming pane", await surfaceStrings(pane), [
          "正在生成",
          "停止",
          "停止生成",
        ]);
      } finally {
        // Let the held reply land either way so later steps start idle.
        await answer.waitFor({ state: "visible", timeout: 5000 });
        await page.unroute("**/api/chat/note/*/stream");
      }
    });

    await runTest(`[${language}] suggestion chip sends a prompt in the UI language`, async () => {
      let sent = "";
      await page.route("**/api/chat/note/*/stream", async (route) => {
        sent = route.request().postDataJSON()?.text ?? "";
        await route.fulfill({
          status: 200,
          contentType: "text/event-stream",
          body: sse([
            { type: "reply_chunk", text: "CHIP_REPLY" },
            { type: "turn_done", final_text: "CHIP_REPLY" },
          ]),
        });
      });
      try {
        const reset = page.locator('[data-testid="discuss-reset"]');
        if (await reset.isEnabled()) await reset.click();
        await page.locator('[data-testid="discuss-suggestion-check"]').click();
        await page
          .locator('[data-testid="discuss-answer"]')
          .filter({ hasText: "CHIP_REPLY" })
          .waitFor({ state: "visible", timeout: 5000 });
        const bubble =
          (await page.locator('[data-testid="discuss-message-user"]').last().textContent()) ?? "";
        if (language === "en") {
          assert(!CJK.test(sent), `English chip sent a Chinese prompt: ${sent}`);
          assert(!CJK.test(bubble), `English chip shows a Chinese message: ${bubble}`);
        } else {
          assert(sent.includes("帮我看看这篇笔记"), `Chinese chip prompt changed: ${sent}`);
        }
      } finally {
        await page.unroute("**/api/chat/note/*/stream");
      }
    });

    await runTest(`[${language}] tool trace, proposal and calling state`, async () => {
      let call = 0;
      await page.route("**/api/chat/note/*/stream", async (route) => {
        call += 1;
        const noteId = new URL(route.request().url()).pathname.match(
          /\/api\/chat\/note\/([^/]+)\/stream$/,
        )?.[1];
        const events =
          call === 1
            ? [
                { type: "tool_call", id: "t1", name: "search_notes", arguments: { query: "retrieval" } },
                {
                  type: "tool_result",
                  id: "t1",
                  name: "search_notes",
                  payload: { results: [{ title: NOTE_TITLE, id: "n1" }] },
                },
                { type: "tool_call", id: "t2", name: "check_current_note", arguments: { instruction: "check" } },
                {
                  type: "tool_result",
                  id: "t2",
                  name: "check_current_note",
                  payload: {
                    note_id: noteId,
                    title: NOTE_TITLE,
                    summary: "One claim needs a source.",
                    count: 1,
                    findings: [{ severity: "high", paragraph: 1, finding: "Missing source." }],
                  },
                },
                { type: "tool_call", id: "t3", name: "get_note", arguments: { id: "missing" } },
                { type: "tool_result", id: "t3", name: "get_note", payload: { error: "note not found" } },
                {
                  type: "tool_call",
                  id: "t4",
                  name: "propose_current_note_edit",
                  arguments: { instruction: "tighten" },
                },
                {
                  type: "tool_result",
                  id: "t4",
                  name: "propose_current_note_edit",
                  payload: {
                    kind: "note_edit_proposal",
                    note_id: noteId,
                    title: NOTE_TITLE,
                    changed: true,
                    // Deliberately not the note's real body, so applying it
                    // later takes the "note changed since the proposal" path.
                    old_body: "Retrieval finds chunks.",
                    new_body: "Retrieval finds chunks; the model answers.",
                  },
                },
                { type: "reply_chunk", text: "Checked the note and drafted an edit." },
                { type: "turn_done", final_text: "Checked the note and drafted an edit." },
              ]
            : [
                { type: "tool_call", id: "t5", name: "search_notes", arguments: { query: "pending" } },
                { type: "reply_chunk", text: "Still looking." },
                { type: "turn_done", final_text: "Still looking." },
              ];
        await route.fulfill({ status: 200, contentType: "text/event-stream", body: sse(events) });
      });
      try {
        await input.fill("check and tighten this note");
        await page.locator('[data-testid="discuss-send"]').click();
        await page
          .locator('[data-testid="discuss-answer"]')
          .filter({ hasText: "drafted an edit" })
          .waitFor({ state: "visible", timeout: 5000 });
        await page
          .locator('[data-testid="tool-trace-propose_current_note_edit"]')
          .waitFor({ state: "attached", timeout: 3000 });
        await page
          .locator('[data-testid="discuss-propose-msg"]')
          .waitFor({ state: "visible", timeout: 3000 });

        await input.fill("keep looking");
        await page.locator('[data-testid="discuss-send"]').click();
        await page
          .locator('[data-testid="discuss-answer"]')
          .filter({ hasText: "Still looking" })
          .waitFor({ state: "visible", timeout: 5000 });

        checkSurface(language, "pane with tool traces", await surfaceStrings(pane), [
          "过程",
          "过程有错误 · 4 个工具",
          "正在调用 1 个工具",
          "工具完成",
          "工具失败",
          "调用工具",
          "1 个发现",
          "已生成可审阅的修改提案",
        ]);
      } finally {
        await page.unroute("**/api/chat/note/*/stream");
      }
    });

    await runTest(`[${language}] stream error message`, async () => {
      await page.route("**/api/chat/note/*/stream", (route) =>
        route.fulfill({
          status: 200,
          contentType: "text/event-stream",
          body: sse([{ type: "error", message: "upstream timeout" }]),
        }),
      );
      try {
        await input.fill("this one fails");
        await page.locator('[data-testid="discuss-send"]').click();
        const error = page.locator('[data-testid="discuss-error"]');
        await error.filter({ hasText: "upstream timeout" }).waitFor({
          state: "visible",
          timeout: 5000,
        });
        checkSurface(language, "stream error", await surfaceStrings(error), ["对谈出错"]);
      } finally {
        await page.unroute("**/api/chat/note/*/stream");
      }
    });

    await runTest(`[${language}] diff review`, async () => {
      const review = page.locator('[data-testid="diff-review"]');
      await review.waitFor({ state: "visible", timeout: 5000 });
      await review.locator(".cm-merge-revert button").first().waitFor({
        state: "attached",
        timeout: 3000,
      });
      checkSurface(language, "diff review", await surfaceStrings(review), [
        "AI 建议的改动",
        "放弃",
        "应用",
        "当前正文",
        "AI 提案",
        "用左侧原文还原右侧这一块",
      ]);
    });

    await runTest(`[${language}] diff apply in flight, then the stale-apply error`, async () => {
      // Hold the "read latest" request so the in-flight label is observable.
      await page.route("**/api/notes/*", async (route) => {
        if (route.request().method() === "GET") {
          await new Promise((r) => setTimeout(r, 1200));
        }
        await route.continue();
      });
      try {
        const apply = page.locator('[data-testid="diff-apply"]');
        await apply.click();
        await page.waitForFunction(
          () => document.querySelector('[data-testid="diff-apply"]')?.disabled === true,
          null,
          { timeout: 1000 },
        );
        checkSurface(language, "diff apply in flight", await surfaceStrings(apply), ["应用中"]);
        const error = page.locator('[data-testid="diff-apply-error"]');
        await error.waitFor({ state: "visible", timeout: 5000 });
        checkSurface(language, "diff apply error", await surfaceStrings(error), ["未应用"]);
        await page.locator('[data-testid="diff-reject"]').click();
        await page
          .locator('[data-testid="diff-review"]')
          .waitFor({ state: "detached", timeout: 3000 });
      } finally {
        await page.unroute("**/api/notes/*");
      }
    });

    await runTest(`[${language}] no unexpected console errors`, () => {
      // AppShell logs the rejected (stale) apply on purpose.
      assertConsoleClean(env, { allowMessages: ["apply AI edit failed"] });
    });
  } finally {
    await teardown();
  }
}

await runLanguage("en");
await runLanguage("zh");
exitAfter();
