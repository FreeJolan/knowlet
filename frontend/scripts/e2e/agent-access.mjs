/**
 * ADR-0030 — external agents through the `knowlet` CLI, seen from the app.
 *
 * P14  a note an agent writes / edits through the CLI shows up in the open
 *      app within a few seconds, without a reload; unsaved input in the
 *      editor is never overwritten by it.
 * P15  an agent-written note carries a visible "written by Claude Code"
 *      mark that goes away once the user edits the note.
 * P12/P13  Settings → Agents installs / removes the `knowlet` command and
 *      the knowlet Skill (into a fake HOME), and explains when the command
 *      can't be installed (outside the desktop app).
 */

import { chmodSync, existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import {
  assert,
  assertConsoleClean,
  expectRow,
  exitAfter,
  runKnowletCli,
  runTest,
  setupTestEnv,
} from "./_fixture.mjs";

const REFRESH_MS = 9000; // poll interval is 3 s; allow a couple of ticks

const editorText = (page) =>
  page.evaluate(() =>
    Array.from(
      document.querySelectorAll('[data-testid="markdown-editor"] .cm-content .cm-line'),
    )
      .map((l) => l.textContent)
      .join("\n"),
  );

async function waitFor(fn, what, timeoutMs = REFRESH_MS) {
  const t0 = Date.now();
  let last;
  while (Date.now() - t0 < timeoutMs) {
    last = await fn();
    if (last) return last;
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error(`timed out waiting for ${what} (last=${JSON.stringify(last)})`);
}

async function floorProbes(page, locator, label) {
  const probe = await locator.evaluate((el) => {
    const r = el.getBoundingClientRect();
    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    return {
      bg: getComputedStyle(el).backgroundColor,
      hitInside: !!hit && (el === hit || el.contains(hit)),
      w: r.width,
      h: r.height,
    };
  });
  assert(probe.w > 0 && probe.h > 0, `${label}: zero-size box`);
  assert(probe.hitInside, `${label}: elementFromPoint(center) lands outside it`);
  return probe;
}

let failed = false;

// ------------------------------------------------------------------ P14 / P15

{
  const env = await setupTestEnv({
    notes: [{ title: "Existing note", body: "hello" }],
    language: "en",
  });
  const { page, baseURL, vaultDir, teardown } = env;
  try {
    await page.goto(baseURL, { waitUntil: "networkidle" });
    await expectRow(page, "Existing note");

    let agentNoteId;

    await runTest("P14: a note an agent creates appears in the open app", async () => {
      const created = runKnowletCli(vaultDir, [
        "notes",
        "new",
        "--title",
        "Agent meeting summary",
        "--body",
        "We decided to ship on Friday.",
        "--agent",
        "claude-code",
      ]);
      agentNoteId = created.id;
      assert(created.origin?.kind === "ai-drafted", "CLI reports the agent mark");
      // No reload, no click: the tree picks it up on its own.
      try {
        await expectRow(page, "Agent meeting summary", REFRESH_MS);
      } catch (e) {
        const diag = await page.evaluate(async () => ({
          visibility: document.visibilityState,
          lastPolled: document.documentElement.dataset.vaultRevision ?? null,
          polls: document.documentElement.dataset.vaultRevisionPolls ?? null,
          refreshes: document.documentElement.dataset.vaultRevisionRefreshes ?? null,
          rows: Array.from(document.querySelectorAll('[role="tree"] .group')).map(
            (el) => el.textContent,
          ),
          serverNow: await (await fetch("/api/vault/revision")).json(),
          tree: JSON.stringify(await (await fetch("/api/tree")).json()).slice(0, 400),
        }));
        console.error("poller diagnostics:", JSON.stringify(diag));
        throw e;
      }
    });

    await runTest("P15: the note shows who wrote it", async () => {
      await (await expectRow(page, "Agent meeting summary")).click();
      const chip = page.locator('[data-testid="origin-chip"]');
      await chip.waitFor({ state: "visible", timeout: 5000 });
      const text = (await chip.textContent()) ?? "";
      assert(text.includes("Written by Claude Code"), `chip text: ${text}`);
      const probe = await floorProbes(page, chip, "origin chip");
      assert(probe.bg !== "rgba(0, 0, 0, 0)", `origin chip is transparent: ${probe.bg}`);
    });

    await runTest("P14: an agent's edit reloads the open note when it is clean", async () => {
      runKnowletCli(vaultDir, [
        "notes",
        "update",
        agentNoteId,
        "--append",
        "Owner: Alice.",
        "--agent",
        "claude-code",
      ]);
      await waitFor(async () => (await editorText(page)).includes("Owner: Alice."), "reload");
      const text = (await page.locator('[data-testid="origin-chip"]').textContent()) ?? "";
      assert(text.includes("Written by Claude Code"), "still untouched by the user");
    });

    await runTest("P15: editing the note yourself clears the mark", async () => {
      await page.locator('[data-testid="markdown-editor"] .cm-content').click();
      await page.keyboard.press("Meta+End");
      await page.keyboard.type(" Checked by me.");
      await waitFor(
        async () => (await page.locator('[data-testid="origin-chip"]').count()) === 0,
        "origin chip to disappear",
      );
      const note = runKnowletCli(vaultDir, ["notes", "show", agentNoteId]);
      assert(note.origin === null, `backend still has origin ${JSON.stringify(note.origin)}`);
      assert(note.body.includes("Checked by me."), "the user's edit was saved");
    });

    await runTest("P14: unsaved input survives an agent's edit to the same note", async () => {
      // Hold the editor's save so its text is still unsaved when the
      // agent writes; release it afterwards.
      let release;
      const held = new Promise((r) => (release = r));
      await page.route(`**/api/notes/${agentNoteId}`, async (route) => {
        if (route.request().method() === "PUT") {
          await held;
        }
        await route.fallback();
      });
      await page.locator('[data-testid="markdown-editor"] .cm-content').click();
      await page.keyboard.press("Meta+End");
      await page.keyboard.type(" MY UNSAVED LINE");
      await new Promise((r) => setTimeout(r, 1500)); // autosave fires and is held
      runKnowletCli(vaultDir, [
        "notes",
        "update",
        agentNoteId,
        "--append",
        "AGENT LINE",
        "--agent",
        "claude-code",
      ]);
      // Give the poller time to notice; the editor must keep the input.
      await new Promise((r) => setTimeout(r, 4500));
      assert(
        (await editorText(page)).includes("MY UNSAVED LINE"),
        "unsaved input was overwritten by the agent's version",
      );
      release();
      await page.unroute(`**/api/notes/${agentNoteId}`);
      // The held save is refused (the note moved on), the agent's version
      // loads, and the user's text is offered back.
      const notice = page.locator('[data-testid="note-conflict-notice"]');
      await notice.waitFor({ state: "visible", timeout: REFRESH_MS });
      const unsaved = (await page.locator('[data-testid="note-conflict-unsaved"]').textContent()) ?? "";
      assert(unsaved.includes("MY UNSAVED LINE"), `recovery text: ${unsaved}`);
      await waitFor(async () => (await editorText(page)).includes("AGENT LINE"), "agent version");
      const onDisk = runKnowletCli(vaultDir, ["notes", "show", agentNoteId]);
      assert(onDisk.body.includes("AGENT LINE"), "agent's write is intact on disk");
    });

    await runTest("console clean", async () => {
      // The held save is refused with 409 by design.
      assertConsoleClean(env, { allowMessages: [/409/] });
    });
  } catch (e) {
    failed = true;
    console.error(e);
  } finally {
    await teardown();
  }
}

// ------------------------------------------------------------------ P12 / P13

const scratch = mkdtempSync(join(tmpdir(), "knowlet-e2e-agent-"));
const fakeHome = join(scratch, "home");
mkdirSync(join(fakeHome, ".claude"), { recursive: true });
const fakeCli = join(scratch, "knowlet-backend");
writeFileSync(fakeCli, "#!/bin/sh\necho fake-cli \"$@\"\n");
chmodSync(fakeCli, 0o755);

{
  const env = await setupTestEnv({
    language: "en",
    env: {
      HOME: fakeHome,
      KNOWLET_DESKTOP_CLI_PATH: fakeCli,
      KNOWLET_DESKTOP_RECENT_VAULTS: join(scratch, "recent-vaults.json"),
    },
  });
  const { page, baseURL, teardown } = env;
  const shim = join(fakeHome, ".local", "bin", "knowlet");
  const skill = join(fakeHome, ".claude", "skills", "knowlet", "SKILL.md");
  try {
    await page.goto(baseURL, { waitUntil: "networkidle" });

    await runTest("P12: Settings → Agents installs the knowlet command", async () => {
      await page.locator('[data-testid="header-settings-button"]').click();
      await page.locator('[data-testid="settings-tab-agents"]').click();
      const panel = page.locator('[data-testid="agent-access-panel"]');
      await panel.waitFor({ state: "visible" });
      const probe = await floorProbes(page, page.locator('[data-testid="settings-dialog"]'), "dialog");
      assert(probe.bg !== "rgba(0, 0, 0, 0)", `settings dialog is transparent: ${probe.bg}`);
      const state = page.locator('[data-testid="agent-cli-state"]');
      assert(((await state.textContent()) ?? "").includes("Not installed"), "starts uninstalled");
      // The PATH check runs the user's login shell (seconds with heavy rc
      // files). Hold it: the install must still show as done right away.
      const heldPathChecks = [];
      await page.route("**/api/agent-access/cli/path", (route) => {
        heldPathChecks.push(route);
      });
      await page.locator('[data-testid="agent-cli-install"]').click();
      await waitFor(
        async () => ((await state.textContent()) ?? "").includes(shim),
        "installed state",
        5000,
      );
      assert(existsSync(shim), "shim written to the fake HOME");
      await waitFor(async () => heldPathChecks.length > 0, "PATH check requested", 5000);
      const notOnPath = page.locator('[data-testid="agent-cli-not-on-path"]');
      assert(!(await notOnPath.isVisible()), "no PATH verdict before the check answers");
      for (const route of heldPathChecks) await route.continue();
      await page.unroute("**/api/agent-access/cli/path");
      // The fake HOME's login shell has no ~/.local/bin on PATH.
      await notOnPath.waitFor({ state: "visible" });
    });

    await runTest("P13: install, then uninstall the skill for Claude Code", async () => {
      const row = page.locator('[data-testid="agent-skill-claude-code"]');
      assert((await row.getAttribute("data-state")) === "notInstalled", "starts uninstalled");
      await page.locator('[data-testid="agent-skill-install-claude-code"]').click();
      await waitFor(async () => (await row.getAttribute("data-state")) === "installed", "installed");
      assert(existsSync(skill), "SKILL.md written");
      await page.locator('[data-testid="agent-try-it"]').waitFor({ state: "visible" });
      await page.locator('[data-testid="agent-skill-uninstall-claude-code"]').click();
      await waitFor(
        async () => (await row.getAttribute("data-state")) === "notInstalled",
        "uninstalled",
      );
      assert(!existsSync(skill), "SKILL.md removed");
    });

    await runTest("P12: uninstall removes the command", async () => {
      await page.locator('[data-testid="agent-cli-uninstall"]').click();
      const state = page.locator('[data-testid="agent-cli-state"]');
      await waitFor(
        async () => ((await state.textContent()) ?? "").includes("Not installed"),
        "uninstalled state",
        5000,
      );
      assert(!existsSync(shim), "shim removed");
    });

    await runTest("P13: keyboard — Esc closes Settings", async () => {
      await page.keyboard.press("Escape");
      await page
        .locator('[data-testid="settings-dialog"]')
        .waitFor({ state: "hidden", timeout: 3000 });
    });

    await runTest("console clean", async () => {
      assertConsoleClean(env);
    });
  } catch (e) {
    failed = true;
    console.error(e);
  } finally {
    await teardown();
  }
}

{
  const env = await setupTestEnv({ language: "en", env: { HOME: fakeHome } });
  const { page, baseURL, teardown } = env;
  try {
    await runTest("P12: outside the desktop app the command can't be installed", async () => {
      await page.goto(baseURL, { waitUntil: "networkidle" });
      await page.locator('[data-testid="header-settings-button"]').click();
      await page.locator('[data-testid="settings-tab-agents"]').click();
      await page
        .locator('[data-testid="agent-cli-desktop-only"]')
        .waitFor({ state: "visible", timeout: 5000 });
      assert(
        (await page.locator('[data-testid="agent-cli-install"]').count()) === 0,
        "no install button without a bundled CLI",
      );
      // Skills can still be installed from the web UI.
      await page
        .locator('[data-testid="agent-skill-install-claude-code"]')
        .waitFor({ state: "visible" });
    });
  } catch (e) {
    failed = true;
    console.error(e);
  } finally {
    await teardown();
    rmSync(scratch, { recursive: true, force: true });
  }
}

exitAfter();
if (failed) process.exitCode = 1;
