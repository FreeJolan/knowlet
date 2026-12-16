/**
 * Phase 1 A app shell — left tree | right note view.
 *
 * Tree mutates the vault, NoteView reads from it. Selection state lives
 * here so a future palette / Cmd+P can also drive it.
 */

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { invoke, isTauri } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import {
  FileText,
  LayoutTemplate,
  Loader2,
  MessageSquare,
  NotebookPen,
  Network,
  Newspaper,
  PanelRight,
  PanelRightOpen,
  RefreshCw,
  Settings as SettingsIcon,
  Tag as TagIcon,
  Trash2,
  Zap,
} from "lucide-react";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useTranslation } from "react-i18next";
import type {
  ImperativePanelGroupHandle,
  ImperativePanelHandle,
} from "react-resizable-panels";

import {
  getDigestStatus,
  getHealth,
  getTree,
  isNoteChangedOnDisk,
  pullDigestSources,
  updateNoteFromLatest,
} from "@/api/client";
import type { ApiError, TreeFolder, TreeNote } from "@/api/types";
import { FavoritesSection } from "@/components/Favorites/FavoritesSection";
import { FileTree } from "@/components/FileTree/FileTree";
import { GraphFocusMode } from "@/components/Graph/GraphFocusMode";
import { NoteView } from "@/components/NoteView/NoteView";
import { CommandPalette } from "@/components/Palette/CommandPalette";
import { buildBuiltinCommands } from "@/components/Palette/commands";
import { RightRail } from "@/components/RightRail/RightRail";
import { SearchFocusMode } from "@/components/Search/SearchFocusMode";
import { DraftsFocusMode } from "@/components/Drafts";
import { DigestFocusMode } from "@/components/Digest";
import { CaptureBox } from "@/components/Capture";
import {
  DesktopUpdateButton,
  DesktopUpdateDialog,
  useDesktopUpdater,
} from "@/components/DesktopUpdate";
import { DiffReview, DiscussPane } from "@/components/Discuss";
import { SettingsDialog } from "@/components/Settings/SettingsDialog";
import { NewDocDialog } from "@/components/NewDoc/NewDocDialog";
import { QuickActionsManager } from "@/components/QuickActions/QuickActionsManager";
import { SyncChip } from "@/components/Sync/SyncChip";
import { TabStrip } from "@/components/TabStrip/TabStrip";
import { TemplateCreateDialog } from "@/components/Templates/TemplateCreateDialog";
import { flushPendingEdits } from "@/lib/pendingEdits";
import { MERGE_OPEN_EVENT, queueMergeOpen } from "@/lib/pendingMergeOpen";
import { TagBrowser } from "@/components/TagBrowser/TagBrowser";
import { TrashPanel } from "@/components/Trash/TrashPanel";
import { Button } from "@/components/ui/button";
import {
  ResizableHandle,
  ResizablePanel,
  ResizablePanelGroup,
} from "@/components/ui/resizable";
import { listQuickActions, runQuickAction } from "@/api/client";
import { QK } from "@/lib/queryClient";
import { hasShortcutModifier } from "@/lib/shortcuts";
import { useVaultRevisionWatcher } from "@/lib/vaultRevision";
import { useTabs } from "@/hooks/useTabs";

/**
 * react-resizable-panels v2 only accepts percent values for defaultSize /
 * minSize / maxSize. We want a px-anchored sidebar (280 px default,
 * 160 px floor) so the tree column doesn't get squeezed unreadable on
 * small windows. Compute the percentage from the live window width and
 * re-derive on resize.
 */
/** Under the desktop shell's 6 s VAULT_SWITCH_SETTLE_TIMEOUT. */
const VAULT_SWITCH_FLUSH_TIMEOUT_MS = 5000;
const DEFAULT_SIDEBAR_PX = 280;
const MIN_SIDEBAR_PX = 160;
const MAX_SIDEBAR_PERCENT = 40;
const DEFAULT_RAIL_PX = 340;
const MIN_RAIL_PX = 240;
const MAX_RAIL_PERCENT = 35;
const RAIL_COLLAPSE_KEY = "knowlet.rail.collapsed.v1";

type ProposedNoteEdit = {
  noteId: string;
  oldBody: string;
  newBody: string;
};

type VaultSwitchPayload = {
  vault?: string;
  vault_name?: string;
};

function isDesktopRuntime(): boolean {
  try {
    return isTauri();
  } catch {
    return false;
  }
}

function pxToPercent(px: number, windowWidth: number): number {
  if (windowWidth <= 0) return 18;
  return (px / windowWidth) * 100;
}

/**
 * Walk the tree depth-first, picking the first note whose title matches
 * `target` case-insensitively. Returns null if nothing matches — for a
 * `[[Title]]` link to a missing note we silently swallow the click; the
 * `kn-wikilink-broken` styling already cues the user.
 */
function findNoteByTitle(root: TreeFolder, target: string): TreeNote | null {
  const lower = target.toLowerCase();
  const stack: TreeFolder[] = [root];
  while (stack.length) {
    const folder = stack.pop();
    if (!folder) continue;
    for (const n of folder.notes) {
      if (n.title.toLowerCase() === lower) return n;
    }
    for (const sub of folder.folders) stack.push(sub);
  }
  return null;
}

export function AppShell() {
  const { t } = useTranslation();
  const qc = useQueryClient();
  // ADR-0030 — pick up notes an AI agent wrote through the CLI.
  useVaultRevisionWatcher();
  // Phase 1 D / D1 — multi-tab basic. The single `selectedNoteId` is
  // now derived from the active tab in `tabsApi`. `setSelectedNoteId`
  // is wrapped in `openNoteInTab` below so every existing call site
  // creates / activates a tab transparently.
  // Tabs are persisted per vault; the vault path comes from /api/health.
  // Resolved once per page load — switching vaults reloads the window.
  const health = useQuery({
    queryKey: QK.health,
    queryFn: getHealth,
    staleTime: Infinity,
    retry: true,
  });
  const tabsApi = useTabs(health.data?.vault ?? null);
  const selectedNoteId = tabsApi.activeId;
  const setSelectedNoteId = tabsApi.openNote;
  const [trashOpen, setTrashOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  // Phase 2 D Slice 2c.3 — palette opens in either "files" mode (⌘K)
  // or "commands" mode (⌘⇧P). The initial mode is reset every time
  // the dialog opens.
  const [paletteInitialMode, setPaletteInitialMode] = useState<
    "files" | "commands"
  >("files");
  // S0 (2026-05-10): the sync inbox / badge / banner / per-note
  // notice are all torn out. Sync redesign restarts at S1 with
  // per-note status indicator. For now: sync runs in the background
  // and surfaces only via CLI (`knowlet sync push|pull|status`).
  // Phase 2 D Slice 2c.2 — `templatesOpen` was the on/off for the
  // legacy manager dialog. Removed in favor of Templates tab. State
  // dropped entirely.
  // When a wikilink request includes a #heading anchor, NoteView remounts
  // for the new note; we stash the hash here so the freshly-mounted
  // preview can scroll to it once headings have ids assigned.
  const [pendingHash, setPendingHash] = useState<string | null>(null);
  // Phase 1 C slice 1: clicking a backlink row asks NoteView to scroll
  // its CodeMirror view to a specific 1-based line.
  const [pendingLine, setPendingLine] = useState<number | null>(null);
  // Phase 1 D slice 1: outline-driven jumps are *intra-note* — they
  // shouldn't auto-switch viewMode the way cross-note navigation
  // (backlinks / wikilinks) does. When this flag is true, NoteView's
  // scroll effects skip the mode switch.
  const [pendingPreserveMode, setPendingPreserveMode] = useState(false);
  // Phase 1 C: right rail collapse toggle. Persisted across reloads so
  // the user's preference sticks.
  const [railCollapsed, setRailCollapsed] = useState<boolean>(() => {
    if (typeof window === "undefined") return false;
    return window.localStorage.getItem(RAIL_COLLAPSE_KEY) === "1";
  });
  // Phase 1 C slice 2: left-rail tab — files (file tree) vs tags (tag browser).
  const [leftTab, setLeftTab] = useState<"files" | "tags" | "templates">(
    "files",
  );
  // When a `#tag` chip in preview is clicked, AppShell hops to the Tags
  // tab and TagBrowser drills into that tag. We pass the requested tag
  // through `pendingTag` so TagBrowser (which just remounted) sees it.
  const [pendingTag, setPendingTag] = useState<string | null>(null);
  // Phase 1 C slice 3 — graph focus mode (Cmd+Shift+G).
  const [graphFocusOpen, setGraphFocusOpen] = useState(false);
  // Phase 1 D slice 1 — Settings dialog (currently only Appearance).
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [updateDialogOpen, setUpdateDialogOpen] = useState(false);
  const desktopUpdater = useDesktopUpdater();
  // Phase 1 D slice 2 — global search focus mode (Cmd+Shift+F).
  const [searchFocusOpen, setSearchFocusOpen] = useState(false);
  // Phase 3 Stage 3 §3.5 — Drafts focus mode (⌘I).
  const [draftsOpen, setDraftsOpen] = useState(false);
  // Stage C2 — digest intake focus mode.
  const [digestOpen, setDigestOpen] = useState(false);
  const [vaultSwitching, setVaultSwitching] = useState<VaultSwitchPayload | null>(
    null,
  );
  const digestStatus = useQuery({
    queryKey: ["digest-status"],
    queryFn: getDigestStatus,
    refetchInterval: 5000,
    staleTime: 2000,
  });
  const digestPullState = digestStatus.data?.status ?? "idle";
  const digestPullRunning = digestPullState === "running";
  const digestTitle = digestPullRunning
    ? `${t("app.digest")} · ${t("digest.pullRunning")}`
    : t("app.digest");
  const pullDigestNow = useCallback(async () => {
    try {
      await pullDigestSources();
    } finally {
      void qc.invalidateQueries({ queryKey: ["digest-status"] });
      void qc.invalidateQueries({ queryKey: ["digest-items"] });
      void qc.invalidateQueries({ queryKey: ["digest-sources"] });
    }
  }, [qc]);

  useEffect(() => {
    if (!isDesktopRuntime()) return;
    // A menu-label update is not worth interrupting the user, but a rejected
    // call (e.g. a missing capability) must leave a trace.
    void invoke("desktop_set_digest_status", {
      status: digestPullState,
    }).catch((err: unknown) => {
      console.error("desktop_set_digest_status failed", err);
    });
  }, [digestPullState]);

  useEffect(() => {
    if (!isDesktopRuntime()) return;
    let disposed = false;
    let unlistenOpen: UnlistenFn | undefined;
    let unlistenPull: UnlistenFn | undefined;
    let unlistenVaultSwitchStart: UnlistenFn | undefined;
    let unlistenVaultSwitchEnd: UnlistenFn | undefined;

    void listen("knowlet-open-digest", () => {
      setDigestOpen(true);
    }).then((unlisten) => {
      if (disposed) {
        unlisten();
      } else {
        unlistenOpen = unlisten;
      }
    });

    void listen("knowlet-pull-digest", () => {
      setDigestOpen(true);
      void pullDigestNow();
    }).then((unlisten) => {
      if (disposed) {
        unlisten();
      } else {
        unlistenPull = unlisten;
      }
    });

    void listen<VaultSwitchPayload>("knowlet-vault-switch-start", (event) => {
      setVaultSwitching(event.payload ?? {});
      // The desktop shell stops this backend next; let pending saves land
      // first. It waits a little longer than this before going ahead.
      void flushPendingEdits(qc, VAULT_SWITCH_FLUSH_TIMEOUT_MS).then(() =>
        invoke("desktop_vault_switch_ready").catch((err: unknown) => {
          console.error("desktop_vault_switch_ready failed", err);
        }),
      );
    }).then((unlisten) => {
      if (disposed) {
        unlisten();
      } else {
        unlistenVaultSwitchStart = unlisten;
      }
    });

    void listen("knowlet-vault-switch-end", () => {
      setVaultSwitching(null);
    }).then((unlisten) => {
      if (disposed) {
        unlisten();
      } else {
        unlistenVaultSwitchEnd = unlisten;
      }
    });

    return () => {
      disposed = true;
      unlistenOpen?.();
      unlistenPull?.();
      unlistenVaultSwitchStart?.();
      unlistenVaultSwitchEnd?.();
    };
  }, [pullDigestNow, qc]);
  // Phase 3 Stage 3 §3.4 — CaptureBox modal (⌘⇧V).
  const [captureOpen, setCaptureOpen] = useState(false);
  const [captureInitialUrl, setCaptureInitialUrl] = useState<string | undefined>();
  // Identifies the current CaptureBox opening, and whether the user has
  // typed / clicked / dropped inside it since (see openCapture).
  const captureSessionRef = useRef(0);
  const captureTouchedRef = useRef(false);
  useEffect(() => {
    if (!captureOpen) return;
    const markTouched = (e: Event) => {
      const target = e.target;
      if (
        target instanceof Element &&
        target.closest('[data-testid="capture-box"]')
      ) {
        captureTouchedRef.current = true;
      }
    };
    const events = ["keydown", "pointerdown", "drop", "paste"] as const;
    for (const ev of events) document.addEventListener(ev, markTouched, true);
    return () => {
      for (const ev of events) {
        document.removeEventListener(ev, markTouched, true);
      }
    };
  }, [captureOpen]);
  // Phase 3 Stage 4 P1 — note-anchored discussion pane (⌘J). Opens
  // beside the active note (Cursor-style); only meaningful with a note
  // selected.
  const [discussOpen, setDiscussOpen] = useState(false);
  // Phase 3 Stage 4 P3/P4 — an AI-proposed edit awaiting the user's
  // diff review. While set, the note column shows the diff instead of
  // the editor. Cleared on accept (after the write) or reject.
  const [proposedEdit, setProposedEdit] = useState<ProposedNoteEdit | null>(
    null,
  );
  const [savingEdit, setSavingEdit] = useState(false);
  // Why the last 应用 didn't write (failed PUT, or the note changed since
  // the proposal). Tied to the proposal it was about, so a new proposal
  // starts clean.
  const [applyEditError, setApplyEditError] = useState<{
    proposal: ProposedNoteEdit;
    message: string;
  } | null>(null);
  // Phase 2 D Slice 2 — 新建文档 dialog. `seedFolder` is the folder
  // pre-selected when the dialog opens (current tree selection or the
  // folder right-clicked from the tree's context menu).
  const [newDocOpen, setNewDocOpen] = useState(false);
  const [newDocSeedFolder, setNewDocSeedFolder] = useState<string>("");
  const [templateCreateOpen, setTemplateCreateOpen] = useState(false);
  // Phase 2 D Slice 2c.2-B' — quick actions manager (⚡).
  const [quickActionsOpen, setQuickActionsOpen] = useState(false);
  const [windowWidth, setWindowWidth] = useState(() =>
    typeof window === "undefined" ? 1400 : window.innerWidth,
  );

  // Phase 1 D / D1 — prune tabs whose note no longer exists in the
  // tree (typical: user deleted the note, or the file was removed
  // out-of-band in Finder). FileTree's useQuery already feeds the
  // QK.tree cache; this useQuery just subscribes so the prune effect
  // re-runs on every tree refetch (delete / restore / new note).
  const treeQuery = useQuery<TreeFolder>({
    queryKey: QK.tree,
    queryFn: getTree,
  });
  // Walk the tree once per tree snapshot, not once per tab change.
  const treeNoteIds = useMemo(() => {
    if (!treeQuery.data) return null;
    const valid = new Set<string>();
    const stack: TreeFolder[] = [treeQuery.data];
    while (stack.length) {
      const f = stack.pop();
      if (!f) continue;
      for (const n of f.notes) valid.add(n.id);
      for (const sub of f.folders) stack.push(sub);
    }
    return valid;
  }, [treeQuery.data]);
  const openTabIds = tabsApi.tabs;
  const closeTabById = tabsApi.closeTab;
  useEffect(() => {
    if (!treeNoteIds) return;
    // Don't prune while a refetch is in flight — a freshly-created
    // note (NewDocDialog / Daily) lands in the tabs the same tick we
    // invalidate QK.tree, but the cached `treeQuery.data` is still
    // the pre-invalidation snapshot until the refetch completes. If
    // we prune here we'd erroneously close the just-created tab.
    if (treeQuery.isFetching) return;
    const stale = openTabIds.filter((id) => !treeNoteIds.has(id));
    for (const id of stale) closeTabById(id);
  }, [treeNoteIds, treeQuery.isFetching, openTabIds, closeTabById]);

  // Phase 2 D Slice 2 — seed folder for the New-doc dialog. Default
  // is the folder of the currently-active note; if no note is open,
  // fall back to vault root. Right-click on a folder in the tree
  // overrides this via `setNewDocSeedFolder` before opening.
  const activeNoteFolder = useMemo(() => {
    if (!selectedNoteId || !treeQuery.data) return "";
    const stack: { folder: TreeFolder; path: string }[] = [
      { folder: treeQuery.data, path: "" },
    ];
    while (stack.length) {
      const node = stack.pop();
      if (!node) continue;
      for (const n of node.folder.notes) {
        if (n.id === selectedNoteId) return node.path;
      }
      for (const sub of node.folder.folders) {
        const subPath = node.path ? `${node.path}/${sub.name}` : sub.name;
        stack.push({ folder: sub, path: subPath });
      }
    }
    return "";
  }, [selectedNoteId, treeQuery.data]);

  const openNewDocDialog = useCallback(
    (seed?: string) => {
      setNewDocSeedFolder(seed ?? activeNoteFolder);
      setNewDocOpen(true);
    },
    [activeNoteFolder],
  );

  // Phase 2 D Slice 3 — Set of pinned tab ids; passed to TabStrip for
  // O(1) lookup during render and reused below by builtinCommands.
  const pinnedSet = useMemo(
    () => new Set(tabsApi.pinned),
    [tabsApi.pinned],
  );
  const tabsActiveId = tabsApi.activeId;
  const tabsCount = tabsApi.tabs.length;
  const tabsCanMoveActiveLeft = tabsApi.canMoveActiveLeft;
  const tabsCanMoveActiveRight = tabsApi.canMoveActiveRight;
  const tabsCloseTab = tabsApi.closeTab;
  const tabsCloseOthers = tabsApi.closeOthers;
  const tabsCloseUnpinned = tabsApi.closeUnpinned;
  const tabsTogglePin = tabsApi.togglePin;
  const tabsMoveActiveLeft = tabsApi.moveActiveLeft;
  const tabsMoveActiveRight = tabsApi.moveActiveRight;

  // Phase 2 D Slice 2c.3 — built-in palette commands. Memoize so cmdk
  // doesn't re-render the list every parent render. Closures capture
  // setters (stable React refs); the only changing inputs are t, the
  // open-new-doc callback, and the tab counts (so close-tab rows
  // appear/disappear correctly when tabs change).
  const builtinCommands = useMemo(
    () =>
      buildBuiltinCommands({
        t,
        setLeftTab,
        setQuickActionsOpen,
        openNewDocDialog,
        setGraphFocusOpen,
        setSearchFocusOpen,
        setSettingsOpen,
        tabs: {
          activeId: tabsActiveId,
          count: tabsCount,
          activeIsPinned: tabsActiveId !== null && pinnedSet.has(tabsActiveId),
          canMoveActiveLeft: tabsCanMoveActiveLeft,
          canMoveActiveRight: tabsCanMoveActiveRight,
          closeActive: () => {
            const id = tabsActiveId;
            if (id) tabsCloseTab(id);
          },
          closeOthers: () => {
            const id = tabsActiveId;
            if (id) tabsCloseOthers(id);
          },
          closeAll: () => tabsCloseUnpinned(),
          togglePinActive: () => {
            const id = tabsActiveId;
            if (id) tabsTogglePin(id);
          },
          moveActiveLeft: () => tabsMoveActiveLeft(),
          moveActiveRight: () => tabsMoveActiveRight(),
        },
      }),
    [
      t,
      openNewDocDialog,
      tabsActiveId,
      tabsCount,
      tabsCanMoveActiveLeft,
      tabsCanMoveActiveRight,
      tabsCloseTab,
      tabsCloseOthers,
      tabsCloseUnpinned,
      tabsTogglePin,
      tabsMoveActiveLeft,
      tabsMoveActiveRight,
      pinnedSet,
    ],
  );

  // Look up the currently-selected note's title from the tree cache so
  // the Backlinks empty-state can render `[[Title]]` correctly. Tree is
  // already cached for the FileTree, so this is free.
  const selectedNoteTitle = useMemo(() => {
    if (!selectedNoteId) return "";
    const tree = treeQuery.data ?? qc.getQueryData<TreeFolder>(QK.tree);
    if (!tree) return "";
    const stack: TreeFolder[] = [tree];
    while (stack.length) {
      const f = stack.pop();
      if (!f) continue;
      for (const n of f.notes) if (n.id === selectedNoteId) return n.title;
      for (const sub of f.folders) stack.push(sub);
    }
    return "";
  }, [selectedNoteId, qc, treeQuery.data]);

  const toggleRail = () => {
    setRailCollapsed((v) => {
      const next = !v;
      if (typeof window !== "undefined") {
        window.localStorage.setItem(RAIL_COLLAPSE_KEY, next ? "1" : "0");
      }
      return next;
    });
  };

  useEffect(() => {
    // At most one width update per frame while the window is dragged.
    let frame: number | null = null;
    const onResize = () => {
      if (frame !== null) return;
      frame = window.requestAnimationFrame(() => {
        frame = null;
        setWindowWidth(window.innerWidth);
      });
    };
    window.addEventListener("resize", onResize);
    return () => {
      window.removeEventListener("resize", onResize);
      if (frame !== null) window.cancelAnimationFrame(frame);
    };
  }, []);

  const sidebarSizes = useMemo(() => {
    // Clamp into a sane band so a tiny window doesn't try to ask for
    // more than max%, and a huge window doesn't pin to 1%.
    const defaultSize = Math.max(
      pxToPercent(MIN_SIDEBAR_PX, windowWidth),
      Math.min(MAX_SIDEBAR_PERCENT, pxToPercent(DEFAULT_SIDEBAR_PX, windowWidth)),
    );
    const minSize = Math.min(
      MAX_SIDEBAR_PERCENT,
      pxToPercent(MIN_SIDEBAR_PX, windowWidth),
    );
    return { defaultSize, minSize };
  }, [windowWidth]);

  const railSizes = useMemo(() => {
    const defaultSize = Math.max(
      pxToPercent(MIN_RAIL_PX, windowWidth),
      Math.min(MAX_RAIL_PERCENT, pxToPercent(DEFAULT_RAIL_PX, windowWidth)),
    );
    const minSize = Math.min(
      MAX_RAIL_PERCENT,
      pxToPercent(MIN_RAIL_PX, windowWidth),
    );
    return { defaultSize, minSize };
  }, [windowWidth]);
  const discussCompactLayout = discussOpen && windowWidth < 900;
  const railVisible = !railCollapsed && !(discussOpen && windowWidth < 900);
  // The rail panel stays mounted and is collapsed while hidden (see the
  // panel group's comment). It is collapsible only then, so it can't be
  // dragged shut; on reappearing it gets its default width back.
  const railPanelRef = useRef<ImperativePanelHandle>(null);
  useLayoutEffect(() => {
    const rail = railPanelRef.current;
    if (!rail) return;
    if (railVisible) rail.resize(railSizes.defaultSize);
    else rail.collapse();
    // Only on show / hide: a window resize must not undo a dragged width.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [railVisible]);
  // Discuss' share of the note column. Opening it applies this as the new
  // panel's default; crossing the breakpoint while it is open keeps the
  // panel mounted, so the new layout's share is applied explicitly.
  const discussShare = discussCompactLayout ? 52 : 38;
  const discussVisible = discussOpen && !!selectedNoteId;
  const discussGroupRef = useRef<ImperativePanelGroupHandle>(null);
  useEffect(() => {
    if (!discussVisible) return;
    discussGroupRef.current?.setLayout([100 - discussShare, discussShare]);
  }, [discussVisible, discussShare]);
  // Reserved for Phase 1 B — when a tree mutation is in flight we may want
  // to mark the editor read-only so the user doesn't type into a stale
  // note that's about to be moved out from under them.
  const [, setTreeBusy] = useState(false);

  // Phase 2 D Slice 2c.2-C' — ⌘⇧D now runs the `today-note` quick
  // action (default-seeded on first /api/quick-actions GET). The
  // standalone CalendarDays header icon was removed in the same
  // slice; the daily flow is just one example of the quick-actions
  // mechanism, teaching the concept by use rather than by docs.
  const openTodayDaily = useCallback(async () => {
    try {
      const actions = await qc.fetchQuery({
        queryKey: QK.quickActions,
        queryFn: listQuickActions,
      });
      const today =
        actions.find((a) => a.id === "today-note") ??
        actions.find((a) => a.shortcut === "Cmd+Shift+D");
      if (!today) {
        // User explicitly deleted today-note. Honor the choice —
        // don't silently re-create. They can rebuild via the
        // manager (⚡) or NewDocDialog "save as quick action".
        return;
      }
      const note = await runQuickAction(today.id);
      setSelectedNoteId(note.id);
      void qc.invalidateQueries({ queryKey: QK.tree });
    } catch (err) {
      console.error("daily-note action run failed", err);
    }
  }, [qc, setSelectedNoteId]);

  // Phase 3 Stage 4 — B1: 今日反思. Open (or create) today's daily note
  // AND open the discussion pane on it in one gesture, so the daily
  // reflect-and-talk habit is a single click. Tone is auto-inferred from
  // what the user writes (warm once it's a journal-ish entry).
  const openReflectToday = useCallback(async () => {
    await openTodayDaily();
    setDiscussOpen(true);
  }, [openTodayDaily]);

  useEffect(() => {
    const openPalette = (e: Event) => {
      const detail = (e as CustomEvent<{ mode?: "files" | "commands" }>).detail;
      setPaletteInitialMode(detail?.mode ?? "files");
      setPaletteOpen(true);
    };
    const openTrash = () => setTrashOpen(true);
    const closeActiveTab = () => {
      if (selectedNoteId) closeTabById(selectedNoteId);
    };
    const openWikilink = (e: Event) => {
      const detail = (e as CustomEvent<{ title: string; hash: string }>).detail;
      if (!detail || !detail.title) return;
      // Resolve title against the cached tree, fetching if absent.
      void (async () => {
        let tree = qc.getQueryData<TreeFolder>(QK.tree);
        if (!tree) {
          tree = await qc.fetchQuery({
            queryKey: QK.tree,
            queryFn: getTree,
          });
        }
        const hit = tree ? findNoteByTitle(tree, detail.title) : null;
        if (!hit) return;
        // If we're already on this note, skip the swap so the preview's
        // scroll position isn't reset; just navigate the hash.
        if (hit.id !== selectedNoteId) setSelectedNoteId(hit.id);
        setPendingPreserveMode(false);
        setPendingHash(detail.hash || null);
      })();
    };
    const openTag = (e: Event) => {
      const detail = (e as CustomEvent<{ tag: string }>).detail;
      if (!detail || !detail.tag) return;
      setLeftTab("tags");
      setPendingTag(detail.tag);
    };
    // Cmd+Shift+G → toggle graph focus mode.
    // Cmd+Shift+F → toggle global search focus mode.
    const onKey = (e: KeyboardEvent) => {
      const mod = hasShortcutModifier(e);
      if (
        mod &&
        e.shiftKey &&
        (e.key === "g" || e.key === "G")
      ) {
        e.preventDefault();
        setGraphFocusOpen((v) => !v);
      }
      if (
        mod &&
        e.shiftKey &&
        (e.key === "f" || e.key === "F")
      ) {
        e.preventDefault();
        setSearchFocusOpen((v) => !v);
      }
      // Phase 2 D Slice 1 — Cmd+Shift+D opens (or creates) today's
      // daily note in a new tab. Idempotent: pressing again on the
      // same day re-activates the existing tab.
      if (
        mod &&
        e.shiftKey &&
        (e.key === "d" || e.key === "D")
      ) {
        e.preventDefault();
        void openTodayDaily();
      }
      // Phase 2 D Slice 2 — Cmd+N opens the New-doc dialog. Seed folder
      // = current active note's folder (or root if none). Skipped when
      // the focused widget already used the key (defaultPrevented).
      if (
        mod &&
        !e.shiftKey &&
        !e.altKey &&
        !e.defaultPrevented &&
        (e.key === "n" || e.key === "N")
      ) {
        e.preventDefault();
        openNewDocDialog();
      }
      // Phase 2 D Slice 2c.2-A' — Cmd+1/2/3 switch the activity bar
      // view directly (笔记 / 标签 / 模板). Skip when modifier
      // combinations would conflict (Shift / Alt held — those are
      // for power-user shortcuts that may bind 1/2/3 themselves).
      if (
        mod &&
        !e.shiftKey &&
        !e.altKey &&
        (e.key === "1" || e.key === "2" || e.key === "3")
      ) {
        e.preventDefault();
        const map = { "1": "files", "2": "tags", "3": "templates" } as const;
        setLeftTab(map[e.key as "1" | "2" | "3"]);
      }
      // Phase 2 D Slice 2c.2-B' — Cmd+Shift+A opens the quick-actions
      // manager. Pairs with the header ⚡ icon below.
      if (
        mod &&
        e.shiftKey &&
        (e.key === "a" || e.key === "A")
      ) {
        e.preventDefault();
        setQuickActionsOpen((v) => !v);
      }
      // Phase 3 Stage 4 P1 — Cmd+J toggles the note-anchored
      // discussion pane (Cursor-style "chat about this note").
      if (
        mod &&
        !e.shiftKey &&
        !e.altKey &&
        (e.key === "j" || e.key === "J")
      ) {
        e.preventDefault();
        setDiscussOpen((v) => !v);
      }
      // Phase 2 D Slice 2c.3 — palette open shortcuts (⌘P / ⌘⇧P) live
      // in App.tsx so they fire even before AppShell mounts; both
      // dispatch `knowlet:open-palette` with a `mode` detail that the
      // listener above reads.
    };
    // Phase 2 D Slice 2c.2 — NewDocDialog footer link dispatches this
    // event. Templates manage now lives in the Templates tab (left
    // rail), per user-story-first redesign 2026-05-10. The legacy
    // TemplatesDialog is kept as a fallback target for callers that
    // still expect dialog UX (none after this slice ships); switch
    // the tab as the primary side effect.
    const openTemplates = () => setLeftTab("templates");
    // FileTree's "+ Note" toolbar button (click) and right-click
    // "New note inside <folder>" both dispatch this event with the
    // seedFolder. Shift+click on the toolbar uses the legacy inline-
    // create path inside FileTree itself.
    const openNewDoc = (e: Event) => {
      const detail = (e as CustomEvent<{ seedFolder?: string }>).detail;
      openNewDocDialog(detail?.seedFolder ?? "");
    };
    // Phase 2 D Slice 2b — when user changes the folder field inside
    // the dialog, sync the seed so FileTree's ghost selection follows.
    // We use a window event (not a prop callback) to break the
    // render cycle that triggered React #185 — see NewDocDialog.tsx.
    const onFolderChange = (e: Event) => {
      const folder = (e as CustomEvent<string>).detail ?? "";
      setNewDocSeedFolder(folder);
    };
    // Phase 3 Stage 3 §3.6 — ⌘⇧V opens CaptureBox. We read the
    // clipboard here (inside the user-gesture handler) and pass the
    // detected URL as initial value if present. navigator.clipboard
    // can reject (permission denied / non-secure context); fall back
    // to opening empty.
    // The read can stay pending for seconds (permission prompt, WebKit's
    // paste callout) while the box is already open; CaptureBox resets its
    // input whenever initialUrl changes, so a late result is only applied
    // if this is still the same open session and the user hasn't started
    // working in the box.
    const openCapture = () => {
      const session = ++captureSessionRef.current;
      captureTouchedRef.current = false;
      setCaptureInitialUrl(undefined);
      const cb = navigator.clipboard;
      if (cb && typeof cb.readText === "function") {
        cb.readText().then(
          (text) => {
            if (captureSessionRef.current !== session) return;
            if (captureTouchedRef.current) return;
            const t = (text ?? "").trim();
            if (t.startsWith("http://") || t.startsWith("https://")) {
              setCaptureInitialUrl(t);
            }
          },
          () => {
            /* clipboard denied — open empty */
          },
        );
      }
      setCaptureOpen(true);
    };
    const openDrafts = () => setDraftsOpen(true);
    const openDigest = () => setDigestOpen(true);
    window.addEventListener("knowlet:open-palette", openPalette);
    window.addEventListener("knowlet:open-trash", openTrash);
    window.addEventListener("knowlet:close-active-tab", closeActiveTab);
    window.addEventListener("knowlet:open-templates", openTemplates);
    window.addEventListener("knowlet:open-new-doc", openNewDoc);
    window.addEventListener("knowlet:new-doc-folder-change", onFolderChange);
    window.addEventListener("knowlet:open-wikilink", openWikilink);
    window.addEventListener("knowlet:open-tag", openTag);
    window.addEventListener("knowlet:open-capture", openCapture);
    window.addEventListener("knowlet:open-drafts", openDrafts);
    window.addEventListener("knowlet:open-digest", openDigest);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("knowlet:open-palette", openPalette);
      window.removeEventListener("knowlet:open-trash", openTrash);
      window.removeEventListener("knowlet:close-active-tab", closeActiveTab);
      window.removeEventListener("knowlet:open-templates", openTemplates);
      window.removeEventListener("knowlet:open-new-doc", openNewDoc);
      window.removeEventListener(
        "knowlet:new-doc-folder-change",
        onFolderChange,
      );
      window.removeEventListener("knowlet:open-wikilink", openWikilink);
      window.removeEventListener("knowlet:open-tag", openTag);
      window.removeEventListener("knowlet:open-capture", openCapture);
      window.removeEventListener("knowlet:open-drafts", openDrafts);
      window.removeEventListener("knowlet:open-digest", openDigest);
      window.removeEventListener("keydown", onKey);
    };
  }, [
    qc,
    selectedNoteId,
    openNewDocDialog,
    openTodayDaily,
    setSelectedNoteId,
    closeTabById,
  ]);

  // Phase 3 Stage 4 P3/P4 — apply an accepted AI edit through the
  // existing atomic note-save (PUT /api/notes), which backs up the
  // previous version (ADR-0018). Nothing is written until the user
  // clicks 应用 in the diff; reject discards.
  const acceptEdit = useCallback(
    async (finalBody: string) => {
      if (!proposedEdit) return;
      const proposal = proposedEdit;
      const { noteId, oldBody } = proposal;
      setSavingEdit(true);
      setApplyEditError(null);
      let stale = false;
      try {
        // Compare against the file as it is now, inside the same per-note
        // write lock as the PUT: if anything rewrote the body since the
        // proposal (autosave, CLI, another window), applying would
        // silently drop that change.
        const updated = await updateNoteFromLatest(noteId, (latest) => {
          if (latest.body !== oldBody) {
            stale = true;
            throw new Error("note changed since the proposal");
          }
          return {
            title: latest.title,
            tags: latest.tags,
            body: finalBody,
            aliases: latest.aliases ?? [],
          };
        });
        qc.setQueryData(QK.note(noteId), updated);
        void qc.invalidateQueries({ queryKey: QK.note(noteId) });
        void qc.invalidateQueries({ queryKey: QK.tree });
        setProposedEdit(null);
      } catch (err) {
        console.error("apply AI edit failed", err);
        // The PUT is conditional on the version read under the lock; a 409
        // means the note was rewritten in between, same as a body mismatch.
        if (isNoteChangedOnDisk(err)) stale = true;
        const detail =
          (err as ApiError)?.detail ??
          (err instanceof Error ? err.message : String(err));
        setApplyEditError({
          proposal,
          message: stale
            ? t("discuss.diff.applyStale")
            : t("discuss.diff.applyFailed", { detail }),
        });
      } finally {
        setSavingEdit(false);
      }
    },
    [proposedEdit, qc, t],
  );

  const noteEditAppliedByAi = useCallback(() => {
    if (!selectedNoteId) return;
    const noteId = selectedNoteId;
    setProposedEdit((current) =>
      current?.noteId === noteId ? null : current,
    );
    void qc.invalidateQueries({ queryKey: QK.note(noteId) });
    void qc.invalidateQueries({ queryKey: QK.tree });
    void qc.invalidateQueries({ queryKey: QK.syncOverview });
    void qc.invalidateQueries({ queryKey: QK.syncUnpushed });
  }, [qc, selectedNoteId]);

  const reviewing =
    proposedEdit !== null && proposedEdit.noteId === selectedNoteId;
  const noteOrDiff =
    reviewing && proposedEdit ? (
      <div className="flex h-full min-h-0 flex-col">
        {applyEditError?.proposal === proposedEdit && (
          <div
            role="alert"
            data-testid="diff-apply-error"
            className="shrink-0 border-b px-3 py-2 text-sm text-destructive"
            style={{ borderColor: "var(--line)", background: "var(--panel)" }}
          >
            {applyEditError.message}
          </div>
        )}
        <div className="min-h-0 flex-1">
          <DiffReview
            oldBody={proposedEdit.oldBody}
            newBody={proposedEdit.newBody}
            saving={savingEdit}
            onAccept={acceptEdit}
            onReject={() => setProposedEdit(null)}
          />
        </div>
      </div>
    ) : (
      <NoteView
        noteId={selectedNoteId}
        pendingHash={pendingHash}
        onPendingHashConsumed={() => setPendingHash(null)}
        pendingLine={pendingLine}
        onPendingLineConsumed={() => setPendingLine(null)}
        preserveViewMode={pendingPreserveMode}
      />
    );

  return (
    <>
      <div
        className="flex h-screen flex-col"
        style={{ background: "var(--bg)" }}
      >
        <header
          className="flex shrink-0 items-center justify-between border-b px-4 py-2"
          style={{ borderColor: "var(--line)", background: "var(--panel)" }}
        >
          <div
            className="font-mono text-xs uppercase tracking-widest"
            style={{ color: "var(--ink-mute)" }}
          >
            {t("app.title")}
          </div>
          <div className="flex items-center gap-1">
            <SyncChip
              onOpenNote={(id) => {
                // Two-path delivery: queue the request so the
                // NoteView's mount-time drain picks it up if the
                // note isn't open yet, AND fire the event so the
                // already-mounted listener (note already open) can
                // react synchronously. takePendingMergeOpen ensures
                // only one of the two paths actually opens the
                // dialog. See lib/pendingMergeOpen for the contract.
                queueMergeOpen(id);
                tabsApi.openNote(id);
                window.dispatchEvent(
                  new CustomEvent<{ noteId: string }>(MERGE_OPEN_EVENT, {
                    detail: { noteId: id },
                  }),
                );
              }}
            />
            <Button
              variant="ghost"
              size="sm"
              onClick={() => {
                setPaletteInitialMode("files");
                setPaletteOpen(true);
              }}
              className="font-mono text-xs"
              title="⌘P · ⌘⇧P for commands"
            >
              <span style={{ color: "var(--ink-mute)" }}>⌘P</span>
              <span className="ml-2">{t("app.quickSwitch")}</span>
            </Button>
            {/* Daily note CalendarDays icon removed 2026-05-10 — the
             *  flow is now a default-seeded quick action mapped to
             *  ⌘⇧D; user finds it (and edits / deletes it) inside
             *  the ⚡ manager. */}
            <Button
              variant="ghost"
              size="icon"
              aria-label={t("app.quickActions")}
              title={t("app.quickActions") + " (⌘⇧A)"}
              onClick={() => setQuickActionsOpen(true)}
              data-testid="header-quick-actions-button"
            >
              <Zap className="size-4" />
            </Button>
            <Button
              variant="ghost"
              size="icon"
              aria-label={t("app.reflectToday")}
              title={t("app.reflectTodayHint")}
              onClick={() => void openReflectToday()}
              data-testid="header-reflect-button"
            >
              <NotebookPen className="size-4" />
            </Button>
            <Button
              variant="ghost"
              size="icon"
              aria-label={t("app.digest")}
              title={digestTitle}
              onClick={() => setDigestOpen(true)}
              data-testid="header-digest-button"
              data-pull-state={digestPullState}
            >
              <span className="relative inline-flex">
                <Newspaper className={digestPullRunning ? "size-4 animate-pulse" : "size-4"} />
                {digestPullRunning && (
                  <RefreshCw
                    className="absolute -right-1.5 -top-1.5 size-3 animate-spin"
                    style={{ color: "var(--accent)" }}
                    data-testid="header-digest-pulling-indicator"
                  />
                )}
              </span>
            </Button>
            <Button
              variant="ghost"
              size="icon"
              aria-label={t("app.discuss")}
              title={t("app.discussHint") + " (⌘J)"}
              onClick={() => setDiscussOpen((v) => !v)}
              disabled={!selectedNoteId}
              data-testid="header-discuss-button"
            >
              <MessageSquare className="size-4" />
            </Button>
            <Button
              variant="ghost"
              size="icon"
              aria-label={t("app.graph")}
              title={t("app.graph") + " (⌘⇧G)"}
              onClick={() => setGraphFocusOpen(true)}
              data-testid="header-graph-button"
            >
              <Network className="size-4" />
            </Button>
            <Button
              variant="ghost"
              size="icon"
              aria-label={t("app.trash")}
              onClick={() => setTrashOpen(true)}
            >
              <Trash2 className="size-4" />
            </Button>
            <DesktopUpdateButton
              updater={desktopUpdater}
              onClick={() => setUpdateDialogOpen(true)}
            />
            <Button
              variant="ghost"
              size="icon"
              aria-label={t("app.settings")}
              onClick={() => setSettingsOpen(true)}
              data-testid="header-settings-button"
            >
              <SettingsIcon className="size-4" />
            </Button>
            <Button
              variant="ghost"
              size="icon"
              aria-label={
                railCollapsed ? t("rail.expand") : t("rail.collapse")
              }
              onClick={toggleRail}
              data-testid="rail-toggle"
            >
              {railCollapsed ? (
                <PanelRightOpen className="size-4" />
              ) : (
                <PanelRight className="size-4" />
              )}
            </Button>
          </div>
        </header>
        <div className="min-h-0 flex-1">
          {/* Panels that come and go (right rail, Discuss) must not re-key
           *  their group: a key change remounts NoteView and drops the
           *  editor's unsaved state, caret and undo history. The rail is
           *  collapsed rather than unmounted: react-resizable-panels v2
           *  crashes ("Panel data not found") when a panel leaves in the
           *  same commit as a sibling's min size forces a resize, which
           *  hiding the rail below 900 px with Discuss open can do. */}
          <ResizablePanelGroup direction="horizontal">
            <ResizablePanel
              id="sidebar"
              order={1}
              defaultSize={sidebarSizes.defaultSize}
              minSize={sidebarSizes.minSize}
              maxSize={MAX_SIDEBAR_PERCENT}
            >
              {/* ``min-w-0`` is the critical flex-child default override:
               *  without it, the row's min-width defaults to its
               *  min-content (the wider of FileTree's header or
               *  FavoritesSection rows), and ResizablePanel can't
               *  shrink the column below that. Result: panel
               *  silently overflows its own flex allocation into the
               *  next panel, occluding content. With ``min-w-0`` we
               *  hand the panel real control over its width. Same
               *  fix on the content column below — every link in the
               *  flex chain has to permit shrinking. */}
              <div className="flex h-full min-h-0 min-w-0">
                {/* Activity bar — vertical icon strip (VS Code style).
                 *  Replaces the horizontal tab row that was eating
                 *  ~30px of vertical room. Icons-only with hover
                 *  tooltips; selected view's icon gets accent left
                 *  border + accent-tint bg. ⌘1/2/3 keyboard direct. */}
                <ActivityBar
                  active={leftTab}
                  onSelect={setLeftTab}
                  t={t}
                />
                <div className="flex min-h-0 min-w-0 flex-1 flex-col">
                  {leftTab === "files" ? (
                    <>
                      <FileTree
                        selectedNoteId={selectedNoteId}
                        onSelectNote={(id) => {
                          setSelectedNoteId(id);
                          setPendingHash(null);
                          setPendingLine(null);
                          setPendingPreserveMode(false);
                        }}
                        onMutating={setTreeBusy}
                        ghostFolder={newDocOpen ? newDocSeedFolder : undefined}
                      />
                      <FavoritesSection
                        selectedNoteId={selectedNoteId}
                        onSelectNote={(id) => {
                          setSelectedNoteId(id);
                          setPendingHash(null);
                          setPendingLine(null);
                          setPendingPreserveMode(false);
                        }}
                      />
                    </>
                  ) : leftTab === "templates" ? (
                    <FileTree
                      selectedNoteId={selectedNoteId}
                      onSelectNote={(id) => {
                        setSelectedNoteId(id);
                        setPendingHash(null);
                        setPendingLine(null);
                        setPendingPreserveMode(false);
                      }}
                      onMutating={setTreeBusy}
                      rootFolderPath="_templates"
                      onCreateTemplate={() => setTemplateCreateOpen(true)}
                    />
                  ) : (
                    <TagBrowser
                      onSelectNote={(id) => {
                        setSelectedNoteId(id);
                        setPendingHash(null);
                        setPendingLine(null);
                        setPendingPreserveMode(false);
                      }}
                      pendingTag={pendingTag}
                      onPendingTagConsumed={() => setPendingTag(null)}
                    />
                  )}
                </div>
              </div>
            </ResizablePanel>
            <ResizableHandle />
            <ResizablePanel
              id="main"
              order={2}
              defaultSize={
                !railVisible
                  ? 100 - sidebarSizes.defaultSize
                  : 100 - sidebarSizes.defaultSize - railSizes.defaultSize
              }
              minSize={30}
            >
              <div className="flex h-full min-h-0 flex-col">
                <TabStrip
                  tabs={tabsApi.displayTabs}
                  activeId={tabsApi.activeId}
                  pinnedSet={pinnedSet}
                  onActivate={tabsApi.setActive}
                  onClose={tabsApi.closeTab}
                  onCloseOthers={tabsApi.closeOthers}
                  onCloseAll={tabsApi.closeUnpinned}
                  onTogglePin={tabsApi.togglePin}
                  onReorder={tabsApi.reorder}
                />
                <div className="min-h-0 flex-1">
                  {/* Always this group, so toggling Discuss (⌘J) or
                   *  crossing the compact breakpoint never moves NoteView
                   *  in the tree (see the outer group's comment). Adding /
                   *  removing the Discuss panel is safe here: the only
                   *  constraint that changes with it is the note panel's
                   *  min size, which never forces that panel to resize. */}
                  <ResizablePanelGroup ref={discussGroupRef} direction="horizontal">
                    <ResizablePanel
                      id="note"
                      order={1}
                      minSize={discussCompactLayout ? 32 : 30}
                    >
                      {noteOrDiff}
                    </ResizablePanel>
                    {discussOpen && selectedNoteId && (
                      <>
                        <ResizableHandle />
                        <ResizablePanel
                          id="discuss"
                          order={2}
                          defaultSize={discussShare}
                          minSize={discussCompactLayout ? 38 : 25}
                          maxSize={70}
                        >
                          <DiscussPane
                            noteId={selectedNoteId}
                            noteTitle={selectedNoteTitle}
                            pendingEdit={
                              proposedEdit && selectedNoteId === proposedEdit.noteId
                                ? {
                                    oldBody: proposedEdit.oldBody,
                                    newBody: proposedEdit.newBody,
                                  }
                                : null
                            }
                            onClose={() => {
                              setDiscussOpen(false);
                              setProposedEdit(null);
                            }}
                            onProposeEdit={(p) => {
                              if (selectedNoteId)
                                setProposedEdit({ noteId: selectedNoteId, ...p });
                            }}
                            onApplyEdit={noteEditAppliedByAi}
                          />
                        </ResizablePanel>
                      </>
                    )}
                  </ResizablePanelGroup>
                </div>
              </div>
            </ResizablePanel>
            {railVisible && <ResizableHandle />}
            <ResizablePanel
              ref={railPanelRef}
              id="rail"
              order={3}
              defaultSize={railVisible ? railSizes.defaultSize : 0}
              minSize={railSizes.minSize}
              maxSize={MAX_RAIL_PERCENT}
              collapsible={!railVisible}
              collapsedSize={0}
            >
              {railVisible && (
                <RightRail
                  noteId={selectedNoteId}
                  noteTitle={selectedNoteTitle}
                  onOpenSource={(sourceId, line) => {
                    if (sourceId !== selectedNoteId)
                      setSelectedNoteId(sourceId);
                    setPendingHash(null);
                    setPendingPreserveMode(false);
                    setPendingLine(line);
                  }}
                  onOpenTarget={(targetId) => {
                    if (targetId !== selectedNoteId)
                      setSelectedNoteId(targetId);
                    setPendingHash(null);
                    setPendingLine(null);
                    setPendingPreserveMode(false);
                  }}
                  onEnterGraphFocus={() => setGraphFocusOpen(true)}
                  onJumpToHeading={(slug, line) => {
                    // Outline click → scroll BOTH panes (preview
                    // anchor + CM line). preserveMode = true tells
                    // NoteView this is an *intra-note* jump, so it
                    // should NOT auto-switch from edit / preview to
                    // split (the user explicitly chose their mode).
                    setPendingPreserveMode(true);
                    setPendingHash(slug);
                    setPendingLine(line);
                  }}
                />
              )}
            </ResizablePanel>
          </ResizablePanelGroup>
        </div>
      </div>
      <TrashPanel
        open={trashOpen}
        onClose={() => setTrashOpen(false)}
        onRestored={(restoredId) => setSelectedNoteId(restoredId)}
      />
      <CommandPalette
        open={paletteOpen}
        initialMode={paletteInitialMode}
        builtinCommands={builtinCommands}
        onClose={() => setPaletteOpen(false)}
        onSelectNote={(id) => {
          setSelectedNoteId(id);
          setPaletteOpen(false);
        }}
      />
      {/* TemplatesDialog removed in 2026-05-10 redesign — templates
       *  manage now lives in the Templates left-rail tab; "use a
       *  template to create a doc" lives in NewDocDialog's template
       *  dropdown. The standalone manager dialog was redundant and
       *  fragmented the user mental model (per user-story-first
       *  redesign discussion). */}
      <GraphFocusMode
        open={graphFocusOpen}
        noteId={selectedNoteId}
        onClose={() => setGraphFocusOpen(false)}
        onOpenNote={(id) => {
          setSelectedNoteId(id);
          setPendingHash(null);
          setPendingLine(null);
          setPendingPreserveMode(false);
        }}
      />
      <SettingsDialog
        open={settingsOpen}
        onClose={() => setSettingsOpen(false)}
        desktopUpdater={desktopUpdater}
        onOpenDesktopUpdate={() => setUpdateDialogOpen(true)}
      />
      <DesktopUpdateDialog
        open={updateDialogOpen}
        onOpenChange={setUpdateDialogOpen}
        updater={desktopUpdater}
      />
      <SearchFocusMode
        open={searchFocusOpen}
        onClose={() => setSearchFocusOpen(false)}
        onOpenNote={(id) => {
          setSelectedNoteId(id);
          setPendingHash(null);
          setPendingLine(null);
          setPendingPreserveMode(false);
        }}
      />
      <DraftsFocusMode
        open={draftsOpen}
        onClose={() => setDraftsOpen(false)}
      />
      <DigestFocusMode
        open={digestOpen}
        onClose={() => setDigestOpen(false)}
        onOpenNote={(id, opts) => {
          setSelectedNoteId(id);
          setPendingHash(null);
          setPendingLine(null);
          setPendingPreserveMode(false);
          if (opts?.discuss) setDiscussOpen(true);
        }}
      />
      <CaptureBox
        open={captureOpen}
        onClose={() => {
          captureSessionRef.current += 1;
          setCaptureOpen(false);
        }}
        initialUrl={captureInitialUrl}
      />
      <NewDocDialog
        open={newDocOpen}
        onClose={() => setNewDocOpen(false)}
        seedFolder={newDocSeedFolder}
        onCreated={(note) => {
          setSelectedNoteId(note.id);
          setPendingHash(null);
          setPendingLine(null);
          setPendingPreserveMode(false);
        }}
      />
      <TemplateCreateDialog
        open={templateCreateOpen}
        onClose={() => setTemplateCreateOpen(false)}
        onCreated={(template) => {
          setLeftTab("templates");
          setSelectedNoteId(template.id);
          setPendingHash(null);
          setPendingLine(null);
          setPendingPreserveMode(false);
        }}
      />
      <QuickActionsManager
        open={quickActionsOpen}
        onClose={() => setQuickActionsOpen(false)}
        onRan={(note) => {
          setSelectedNoteId(note.id);
          setPendingHash(null);
          setPendingLine(null);
          setPendingPreserveMode(false);
        }}
      />
      {vaultSwitching && (
        <VaultSwitchBlockingOverlay vaultName={vaultSwitching.vault_name} />
      )}
    </>
  );
}

function VaultSwitchBlockingOverlay({ vaultName }: { vaultName?: string }) {
  const { t } = useTranslation();
  return (
    <div
      className="fixed inset-0 z-50 grid place-items-center bg-black/20 px-4 backdrop-blur-[2px]"
      data-testid="app-vault-switch-overlay"
      role="status"
      aria-live="polite"
      aria-busy="true"
    >
      <div
        className="flex w-full max-w-sm flex-col items-center gap-3 rounded-lg border px-5 py-6 text-center shadow-xl"
        style={{
          borderColor: "var(--line)",
          background: "var(--panel)",
          color: "var(--ink)",
        }}
      >
        <div
          className="grid size-12 place-items-center rounded-full"
          style={{ background: "var(--accent-tint-2)" }}
        >
          <Loader2 className="size-6 animate-spin text-[var(--accent-2)]" />
        </div>
        <div>
          <div className="text-base font-semibold">
            {vaultName
              ? t("vaultSwitch.opening", { name: vaultName })
              : t("vaultSwitch.openingUnnamed")}
          </div>
          <div className="mt-1 text-sm text-[var(--ink-soft)]">{t("vaultSwitch.hint")}</div>
        </div>
      </div>
    </div>
  );
}

/** Phase 2 D Slice 2c.2-A' — VS Code-style activity bar.
 *
 *  3 icons (笔记 / 标签 / 模板) at 40px width. Selected gets
 *  `--accent-tint` background + 2px accent left bar. Tooltip via
 *  `title` attribute carries the i18n name + ⌘<n> shortcut hint.
 */
function ActivityBar({
  active,
  onSelect,
  t,
}: {
  active: "files" | "tags" | "templates";
  onSelect: (v: "files" | "tags" | "templates") => void;
  t: (key: string) => string;
}) {
  const items: {
    key: "files" | "tags" | "templates";
    icon: typeof FileText;
    label: string;
    shortcut: string;
    testid: string;
  }[] = [
    {
      key: "files",
      icon: FileText,
      label: t("tree.tabNotes"),
      shortcut: "⌘1",
      testid: "activity-bar-notes",
    },
    {
      key: "tags",
      icon: TagIcon,
      label: t("tree.tabTags"),
      shortcut: "⌘2",
      testid: "activity-bar-tags",
    },
    {
      key: "templates",
      icon: LayoutTemplate,
      label: t("tree.tabTemplates"),
      shortcut: "⌘3",
      testid: "activity-bar-templates",
    },
  ];
  return (
    <div
      data-testid="activity-bar"
      className="flex shrink-0 flex-col items-center gap-1 py-2"
      style={{
        width: 40,
        borderRight: "1px solid var(--line)",
        background: "var(--bg-1)",
      }}
    >
      {items.map(({ key, icon: Icon, label, shortcut, testid }) => {
        const isActive = active === key;
        return (
          <button
            key={key}
            type="button"
            onClick={() => onSelect(key)}
            aria-pressed={isActive}
            aria-label={label}
            title={`${label} (${shortcut})`}
            data-testid={testid}
            className="relative flex size-7 items-center justify-center rounded-md transition-colors hover:text-[color:var(--ink)]"
            style={{
              color: isActive ? "var(--accent-2)" : "var(--ink-mute)",
              background: isActive ? "var(--accent-tint)" : "transparent",
            }}
          >
            {isActive && (
              <span
                aria-hidden="true"
                className="absolute"
                style={{
                  left: -8,
                  top: 4,
                  bottom: 4,
                  width: 2,
                  background: "var(--accent)",
                  borderRadius: 1,
                }}
              />
            )}
            <Icon className="size-4" />
          </button>
        );
      })}
    </div>
  );
}
