# Changelog

## [0.0.30] - 2026-12-17

Desktop

- After an update, the app now shows the new version right away. Before,
  it could keep showing the previous version's screens for a few hours
  after updating, so new features such as Settings → Agents were missing
  until it was restarted later.
- Settings → Agents opens immediately. Checking whether your terminal can
  find the `knowlet` command no longer holds up the page or the install
  buttons; the hint appears when the check finishes.

## [0.0.29] - 2026-12-16

Use your knowledge base from Claude Code, Codex, Antigravity and other AI
agents, through the `knowlet` command.

Agents

- Settings → Agents installs a `knowlet` command and a Knowlet skill for
  Claude Code, Codex / Cursor / Gemini CLI and Antigravity. Ask your agent
  to search, read, save, append to or organize notes; it works whether or
  not the app is open, and finds the vault the app has open.
- Notes an agent writes show "Written by Claude Code" (or the agent's name)
  until you edit them yourself. Agents only write when you ask, and every
  overwrite is backed up first.
- The app picks up changes made outside it (by an agent or the command)
  within a few seconds, without a reload. Text you are still typing is
  never overwritten; if the note changed meanwhile, your text is kept and
  offered back.

Command line

- New: `knowlet search`, `notes show / new / update / folders`,
  `vault current`, `cards rate`, `user set`, `drafts new` and
  `knowlet agent` (install the skill and the command).
- Every data command takes `--json`: one JSON document on success, a JSON
  error and a non-zero exit code on failure, and no prompt that could hang
  a script. JSON output always carries complete note ids.
- `notes update` can append instead of rewriting, and refuses to overwrite
  a note that changed since you read it (`--base-updated-at`).
- A restored note is searchable again right away, and a note moved outside
  Knowlet is still found by its id.

Desktop

- The app and the `knowlet` command start much faster: each command now
  takes about 0.3 s instead of 4-6 s, and the app's backend no longer
  unpacks itself on every launch.

## [0.0.28] - 2026-12-15

Desktop follow-up release: web links open in your browser, switching
vaults keeps your settings, and the vault launcher can update the app and
follows the app language.

Desktop

- Web links (http and https) in notes, Digest drafts, source fields and AI
  conversations open in the system browser instead of replacing the Knowlet
  window. Internal links, tags and downloads work as before; other kinds of
  links are refused with a notice, and a quick double click opens the page
  once.
- Switching vaults keeps the theme, open tabs, Discuss history and
  unsaved-text recovery: the next vault's backend now reuses the same local
  port instead of a temporary one. Edits still waiting to be autosaved are
  saved before the switch, and if the other vault fails to open, the vault
  you were in opens again.
- The vault launcher checks for updates and can install them, so a version
  whose backend fails to start can still be updated from inside the app.
- The vault launcher and the vault-switching screen follow the app language
  (English or Chinese).
- Long error messages stay inside the update dialog, and a failed install
  reads "Update failed" rather than "Update check failed".

Editor and app

- The Discuss pane, its edit review and its tool steps follow the app
  language instead of always showing Chinese, and the two suggestion chips
  send their prompt in that language.
- In a narrow editor column, a note's title is no longer squeezed to a few
  letters per line; the toolbar next to it moves below instead.
- A new template is already in the Templates tree when its dialog closes.
- Opening a Digest card's source link from the keyboard no longer also
  selects the card, and a source toggle shows its new state right away.
- Error messages in the Digest chats and the untitled-note label in the
  file tree follow the app language.

## [0.0.27] - 2026-12-15

Bug fix release from a second full-codebase review: a smoother desktop
launch, Drive sync data-safety fixes, and about 75 other fixes.

Desktop

- The app window no longer grows, shrinks and grows again at launch. A
  window saved as maximized had its size restored twice (and macOS zooms
  toggle), and every window was shown before its saved size applied. Windows
  now appear once, at their final size, after their content has loaded.
- Settings kept in the app (theme, open tabs, unsaved-text recovery) survive
  restarts: the local backend keeps the same port instead of a new random
  one each launch.
- Vaults under the home folder are no longer rejected as "nested" when a
  global `~/.knowlet` folder exists.
- "Restore from Drive" lists vaults with long or bracketed names correctly.
- Open Recent opens the vault the menu shows, an error opening a recent
  vault stays on screen, the Digest menu shows the real status, and a Drive
  connect started from the launcher stops when the app quits.

Sync

- Reconnecting Drive no longer overwrites local edits to notes, cards and
  other vault files with older Drive copies; anything overwritten is backed
  up first.
- Cards, favorites, profile and other vault files edited on two devices are
  settled (newer wins, the other copy is backed up) instead of retrying
  forever, and first pushes reuse an existing Drive copy instead of creating
  duplicates that flip back and forth.
- A save that lands while a note is being pushed is no longer marked as
  synced without being uploaded.
- Saving a conflict merge no longer overwrites remote edits made while the
  merge view was open, and the editor shows the merged text afterwards.
- Snapshot and backup restores are no longer undone by the next sync, files
  already deleted on Drive stop showing a sync error, `knowlet sync push`
  pushes only changed notes, and a custom `sync.token_path` works.
- Settings pulled from another device no longer stop later LLM setting
  changes from taking effect.

Notes and vault data

- Notes saved with a UTF-8 BOM (Windows editors) keep their frontmatter.
- Obsidian-style notes: properties with date or yes/no keys can be edited,
  notes without an `id` get only that line added (comments and key order
  are kept, with a backup), and notes without `updated_at` can be saved.
- Notes with broken frontmatter keep one id across restarts, duplicated
  note files become separate notes, and notes that can't be read are
  reported instead of silently disappearing from the index.
- Favorites are no longer dropped while the index is being rebuilt.
- Backlinks and the graph open in about 0.1 s on a 5,000-note vault instead
  of about 3 s.
- Folders can be renamed by case only, and can't be renamed to the reserved
  `_attachments` or `_templates` names.

Editor and app

- Toggling Discuss or the right rail, or switching tabs, while a save is in
  flight no longer reloads older text and reports a false "changed on
  another device" conflict.
- After a conflict merge the editor shows the merged text, so the next
  autosave no longer writes the old text back over it.
- An image upload or `/` template insert that finishes after switching
  notes is written into the right note instead of leaving a placeholder.
- Inline rename and title edits no longer commit early when confirming a
  Chinese or Japanese IME candidate with Enter in the desktop app.
- The editor no longer reconfigures itself on every keystroke (typing
  slowed down over long sessions in split mode); split-mode scroll sync
  keeps working after switching notes.
- Adding the first tag or alias keeps the input open, `{{date}}` uses the
  local date, and on macOS Ctrl+N / Ctrl+P move the cursor again instead of
  opening New Document and the palette.
- Typing in the template or New Document dialog no longer jumps into the
  title field when the app is busy.
- File-tree rename, move and delete failures, and refused draft, quick
  action and AI settings saves, now say why.
- Digest review: a draft generated for one item no longer appears on
  another, a pending AI diff is shown again when you come back, the folder
  dialog fits the window, and closing the review stops a running reply.
- The Tags tab fills the sidebar, the palette can pick between notes with
  the same title, and pressing Enter right after typing a search opens a
  result for what you typed.

Import and export

- Vault export archives no longer contain API keys; restored configs are
  owner-only.
- Merge-imported Obsidian notes are titled from their filename instead of
  "Untitled"; the CLI merge skips notes that already exist and templates,
  like the app does; notes in the trash can be restored from a backup.
- Large imports no longer freeze the app, and imported notes sync to Drive.

AI and digest

- Feed items are no longer lost when the AI provider is down or a reply is
  cut off; failed, truncated and errored replies are treated as failures,
  and replies a proxy sends only at the end are no longer empty.
- Questions such as "这段需要修改吗？" or "what is the difference…" are
  answered instead of being treated as edit requests.
- Short feed summaries keep their text, an already-included item can't be
  drafted twice, quiz answers aren't marked correct when grading fails, and
  URL fetches block compressed-size bombs and more internal addresses.

CLI

- `config set` refuses invalid values instead of breaking every command,
  and a broken `config.toml` gives a readable error.
- Titles with square brackets print correctly, `$EDITOR` values with
  arguments work, `discuss` and `check-note` accept the id prefixes `ls`
  prints, and several commands report failures with a non-zero exit code.

## [0.0.26] - 2026-11-21

Audit fix release: data-safety, sync, security and reliability fixes from a
full-codebase review (149 findings).

Data safety

- Google Drive sync no longer treats a failed or truncated Drive listing as
  "everything was deleted remotely". Before, an offline or rate-limited sync
  check could move every synced note to the trash and permanently delete
  attachments, drafts and cards.
- Attachments are never permanently deleted from Drive while the app is
  still starting up.
- Saves that land during a push or pull, and local edits to a note deleted
  on another device, are no longer lost. Resolving a conflict with the
  remote version backs up the local copy first, and conflict merges keep the
  note's kind, folder and custom fields.
- The editor no longer rolls back text typed while a save is in flight, and
  tag/title edits can no longer overwrite newer text.
- A stale editor can no longer overwrite changes pulled from Drive: the save
  is refused and the latest version is loaded.
- Deleting a folder moves non-Markdown files (images, PDFs, …) to the trash
  instead of deleting them. Trashing or restoring a note with broken
  frontmatter keeps the original text.
- Custom frontmatter fields (for example Obsidian properties) survive edits,
  and notes without an id get one stable id instead of a new one on every
  read.
- Importing a vault archive can no longer write outside the import folder or
  overwrite existing notes; export and import skip the trash.
- Sync-driven local deletes, old conversations and rejected drafts go to the
  trash or an archive instead of being deleted.

Security

- The local server rejects requests from other websites (cross-site writes
  and DNS rebinding) and caps upload and import sizes.
- The app no longer serves files outside its bundle, the saved LLM key is
  only sent to the saved endpoint, and dev-only endpoints require
  `KNOWLET_DEV=1`.
- URL capture refuses local and private network addresses and oversized
  downloads.

AI and chat

- Questions and negations such as "先不要应用修改" no longer trigger note or
  draft edits.
- An interrupted tool call no longer corrupts the saved conversation, and a
  reply the model writes after a tool call is no longer dropped.
- Edit proposals for long notes get enough output budget, LLM requests time
  out instead of hanging, and changing the base URL or key takes effect
  without a restart.
- Draft chat uses the draft tools instead of note tools that always failed.

Desktop and release

- Quitting the app shuts the backend down gracefully instead of leaving the
  Python process running, and a failing default vault falls back to the
  vault picker instead of crash-looping.
- The app checks that it is talking to its own backend on startup.
- The macOS update package is built after notarization, bundled backend
  dependencies come from `uv.lock`, and pre-release tags are never published
  as the latest update.

Other fixes

- Inline `#tags` ignore issue numbers and hex colours, and tags removed in
  the tag strip no longer come back on save.
- Switching to an embedding model with the same dimension requires a rebuild
  instead of silently mixing vectors; re-indexing removes stale vectors.
- RSS and URL fetches time out, one bad item no longer aborts a digest
  source, and mining runs no longer produce duplicate drafts.
- CLI: destructive commands refuse ambiguous id prefixes, `config show` masks
  API keys, irreversible commands ask for confirmation, and CLI note changes
  (including AI edits from `knowlet discuss`) are synced to Drive.
- Performance: no more quadratic work in structure signals and orphan
  detection, one Drive listing per sync check instead of one request per
  note, and fewer re-renders and effect re-runs in the app shell.

## [0.0.25] - 2026-08-03

Markdown editing fixes release.

- Restore ordered and unordered list markers in rendered Markdown while
  keeping task-list checkboxes free of duplicate bullets.
- Preserve rich clipboard formatting when pasting into the Markdown editor,
  including headings, emphasis, links, lists, tables, task lists, code, and
  images.
- Keep plain-text and image-file paste behavior unchanged, with regression
  coverage for rich text and the existing image upload flow.

## [0.0.24] - 2026-06-05

Drive trash restore hotfix release.

- Filter Drive appData file listings with `trashed=false` so notes that were
  deleted and synced to Drive trash are not materialized again by restore or
  preflight.
- Apply the same trash filter to remote Vault discovery and heartbeat lookups,
  preventing stale registry or heartbeat entries from influencing new-device
  recovery and multi-device presence.
- Add regressions for appData revision listing, remote Vault registry listing,
  and heartbeat lookup query shapes.

## [0.0.23] - 2026-06-04

Drive sync data boundary release.

- Expand Google Drive sync beyond notes and attachments to user profile, cards,
  drafts, mining tasks, digest sources/items, Quick Actions, favorites, quizzes,
  wiki schema, and a scrubbed public config snapshot.
- Keep device-specific and sensitive state local, including API keys, OAuth
  tokens, raw config secrets, indexes, caches, logs, backups, and local sync
  event databases.
- Restore synced vault files through the same Drive appData namespace so a
  recovered vault preserves non-note user data as well as the original note
  folder organization.
- Make `knowlet sync push` without a note id push the full syncable vault set,
  while preserving single-note push behavior when a note id is provided.
- Add regression coverage for syncable vault-file inventory, store dirty/delete
  hooks, config snapshot scrubbing, generic Drive restore, and Drive-side
  deletion materialization.

## [0.0.22] - 2026-06-04

Remote Drive Vault restore release.

- Add a desktop Restore from Drive flow so a new device can connect the same
  Google Drive account, discover existing remote Vaults, choose a local folder,
  bind the remote vault identity, and restore scoped appData before opening.
- Add a Drive appData Vault registry with legacy scoped-name discovery so
  existing synced Vaults can be found without copying `.knowlet/vault.json`.
- Add CLI parity with `knowlet sync vaults --json` and
  `knowlet sync restore-vault --remote-vault-id ... --to ...`.
- Improve the Discuss composer with a larger default input, drag resizing,
  long-form Markdown writing mode, and more stable long-form caret E2E
  coverage.
- Document that Vault identity is the stable sync id, not the folder name;
  creating a same-named Vault does not bind old remote data.

## [0.0.21] - 2026-06-03

Creation loading states release.

- Show explicit spinner and busy text while creating notes, templates, and
  Quick Actions so slow requests do not look stuck.
- Disable create dialogs, Quick Action rows, and command-palette action
  selection while the underlying create request is in flight.
- Add file-tree pending-row spinner feedback for newly submitted notes.
- Add E2E coverage for note creation, template creation, Quick Action save,
  Quick Action manager run, and command-palette Quick Action run loading states.

## [0.0.20] - 2026-06-03

Vault management and desktop data isolation release.

- Add a blocking Vault-switch progress overlay for desktop launcher and native
  menu switch paths so users can see that Knowlet is starting and checking the
  selected vault.
- Add a native `Manage Vaults...` menu entry that opens the desktop Vault
  manager for recent-vault management, creation, and opening flows.
- Keep production and developer/test desktop app state separate for recent
  vaults and restored window geometry.
- Add E2E coverage that Quick Actions created from a selected template apply
  the template body when run.

## [0.0.19] - 2026-06-02

Desktop right-click delete confirmation release.

- Replace the file-tree delete path's native browser confirmation with an
  app-owned confirmation dialog so the macOS desktop WebView can reliably
  complete right-click deletes.
- Prevent context-menu delete clicks from activating the note row underneath.
- Add E2E regressions for cancel, confirm, no native `window.confirm`, and
  no accidental note activation before deletion.

## [0.0.18] - 2026-06-02

Right-click delete hotfix release.

- Defer note and folder delete confirmation until after the file-tree context
  menu closes, avoiding the macOS desktop WebView no-response path.
- Add a Chinese UI E2E regression that verifies right-click delete sends the
  delete request only after confirmation runs outside the active context menu.

## [0.0.17] - 2026-06-02

AI diff application and sync visibility release.

- Add an `apply_current_note_edit` AI tool that can write the currently
  visible note diff only after the user explicitly asks to apply, accept,
  confirm, save, or commit the change.
- Pass the Discuss pane's pending diff into note chat requests so AI-driven
  application follows the same reviewed-diff contract as the manual button.
- Add a header sync overview showing whether local changes are still pending
  upload to Google Drive, with a "sync now" action that queues first-push notes
  and kicks the drainer immediately.
- Add backend and E2E regressions for explicit AI diff application and sync
  overview behavior.

## [0.0.16] - 2026-06-02

Note deletion hotfix release.

- Make note deletion tolerate legacy `notes/...` index paths, stale index
  paths, and already-missing files so the UI can always clear the row and
  propagate the delete intent to sync.
- Add regressions for dirty index-path deletion and stale-row cleanup.

## [0.0.15] - 2026-06-02

Creation and template UX release.

- Add a dedicated template creation flow with template-specific title, body,
  and default kind controls instead of reusing the normal new-note dialog.
- Let Quick Actions inherit note kind from their selected template, defaulting
  to knowledge when no template is selected.
- Make the built-in today-note Quick Action use a reference-kind daily
  template, so today's default note is classified as reference material.
- Add centered empty-state creation affordances for fresh note vaults and
  empty template libraries.
- Fix deletion for nested index-path notes so notes can reliably be moved to
  trash from the UI.

## [0.0.14] - 2026-05-31

Desktop vault deletion and sync namespace release.

- Add a desktop vault deletion flow that removes a vault from the recent list
  by default, with an explicit opt-in checkbox to move local files to the
  system Trash.
- Scope new Google Drive appData files by stable vault id so multiple Knowlet
  vaults can share one Google account without mixing notes, Raw Info, digest
  source configs, attachments, or heartbeats.
- Preserve tracked legacy sync files while ignoring unrelated remote appData
  objects from other vaults during freshness checks and preflight materializing.

## [0.0.13] - 2026-05-31

Desktop sync OAuth hotfix release.

- Fix the Google Drive realtime freshness gate after OAuth connect by passing
  the `DriveClient` wrapper to the freshness layer instead of the raw Google
  Drive service object.
- Add regressions for the post-connect preflight bootstrap and the existing
  Drive changes freshness probe.

## [0.0.12] - 2026-05-31

Desktop window restoration release.

- Remember and restore the desktop main window and vault launcher size,
  position, maximized state, and fullscreen state across app restarts and
  updater relaunches.
- Restore windows before showing them to avoid visible default-position jumps.
- Keep window visibility out of persisted state so macOS close-to-hide does not
  make the next launch invisible.

## [0.0.11] - 2026-05-31

Desktop sync dependency hotfix release.

- Bundle the Google Drive sync extra into desktop backend sidecars so Drive
  OAuth can import `google_auth_oauthlib` inside the signed app.
- Add a packaging regression test that prevents future desktop releases from
  omitting the sync extra.

## [0.0.10] - 2026-05-31

Sync v2 CI repair release.

- Interpret digest source success timestamps using the user's local calendar
  day so daily auto-pull checks behave correctly near UTC/local midnight.
- Stabilize the daily digest auto-pull regression test so CI no longer depends
  on the date the suite happens to run.

## [0.0.9] - 2026-05-31

Sync v2 multi-device release.

- Default Google Drive sync to multi-device realtime mode, with a separate
  backup-only mode for single-device users.
- Add a lightweight Drive freshness probe that only blocks the app after
  remote changes are detected or the app cannot prove local data is current.
- Add blocking sync UX for confirmed remote updates and an offline fallback
  path when Drive cannot be reached.
- Sync Digest Source configuration and Raw Info inbox JSON through Drive
  appData alongside notes and attachments.
- Update sync docs and roadmap to retire the old Auto / Strict / Lax model.

## [0.0.8] - 2026-05-31

Desktop new-vault tree hotfix release.

- Default fresh vaults to the bundled embedding backend so the self-contained
  desktop sidecar can open a new vault without optional ML dependencies.
- Fall back to the bundled embedding backend when an older vault is configured
  for `sentence_transformers` but the optional package is not installed.
- Make config writes use unique temporary files so parallel config updates do
  not collide on `.knowlet/config.toml.tmp`.

## [0.0.7] - 2026-05-31

Desktop vault open hotfix release.

- Allow the desktop/web backend to start when a vault has no LLM API key.
- Keep local note browsing and the file tree available while AI credentials are
  unconfigured.
- Preserve the stricter API-key requirement for the chat-first CLI bootstrap.

## [0.0.6] - 2026-05-31

Desktop vault creation release.

- Add a first-run Vault Launcher for creating or opening a Knowlet vault when
  no valid vault is already selected.
- Add a native `Vault > New Vault...` action and a launcher flow that creates a
  new folder from the chosen parent directory and vault name.
- Handle existing-folder edge cases: empty folders require explicit
  confirmation, non-empty folders are blocked with a suggested alternate name,
  and already-initialized vaults are opened instead of re-created.
- Reject nested vaults during both creation and open-vault validation.

## [0.0.5] - 2026-05-31

Desktop startup hotfix release.

- Fix a Tauri startup crash caused by resolving the desktop config directory
  while the initial native menu is still being built.
- Keep the initial native menu path-free, then refresh recent-vault entries
  after desktop setup has initialized app path state.
- Add a regression test that guards the desktop bootstrap menu against
  reintroducing path-dependent initialization.

## [0.0.4] - 2026-05-31

Desktop updater ACL repair release.

- Allow the signed desktop shell to use updater and relaunch commands from the
  app's loopback backend URL.
- Add a regression test that prevents future updater releases from omitting the
  loopback Tauri capability.
- Keep the app version, desktop package version, and Python package version in
  sync for the repair release.

## [0.0.3] - 2026-05-30

Desktop daily dogfood release.

- Remember recent vaults and reopen the most recent valid vault on launch.
- Add native `Vault` menu actions for opening a vault, opening recent vaults,
  and switching vaults without restarting the desktop app.
- Add native `Digest` menu actions and status bridging for opening Digest and
  pulling sources from the macOS menu bar.
- Harden desktop backend lifecycle with readiness checks, per-vault backend
  startup logs, clearer startup diagnostics, and parent-process watchdog
  cleanup.
- Preserve normal macOS behavior by hiding the main window on close and
  restoring it from the Dock.

## [0.0.2] - 2026-05-30

Desktop updater UX release.

- Add in-app update discovery, status, download progress, install, and restart flow for signed Tauri updater artifacts.
- Add a desktop settings panel for manual update checks while keeping update actions hidden in the plain browser runtime.
- Add the Tauri process plugin permission needed to relaunch Knowlet after update installation.
- Keep lint from scanning generated Tauri build assets after desktop builds.

## [0.0.1] - 2026-05-30

First Knowlet macOS desktop dogfood build.

- Universal macOS app for Apple Silicon and Intel Macs.
- Self-contained React frontend bundle.
- Self-contained Python backend sidecars packaged with the app.
- Developer ID signing, Apple notarization, stapling, and Gatekeeper verification.

Known gaps:

- Updater feed and signed updater artifacts are prepared; in-app update prompt/install UX is not implemented yet.
- No menu bar/background Stage C pull surface yet.
- LLM provider credentials remain user/vault configuration and are not bundled.
