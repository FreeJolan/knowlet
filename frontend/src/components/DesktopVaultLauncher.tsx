import { invoke, isTauri } from "@tauri-apps/api/core";
import {
  AlertTriangle,
  CheckCircle2,
  Cloud,
  Download,
  FolderOpen,
  HardDrive,
  Loader2,
  Plus,
  RefreshCw,
  Trash2,
  X,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

type RecentVaultSummary = {
  name: string;
  parent: string;
  path: string;
};

type NewVaultPreviewStatus =
  | "ready"
  | "existing_empty"
  | "existing_non_empty"
  | "existing_vault"
  | "invalid";

type NewVaultPreview = {
  status: NewVaultPreviewStatus;
  name: string;
  parent: string;
  target: string;
  can_create: boolean;
  requires_empty_dir_confirmation: boolean;
  message: string;
  suggested_name: string | null;
};

type DriveAccountStatus = {
  connected: boolean;
  user_email: string | null;
  user_display_name: string | null;
};

type RemoteVaultSummary = {
  vault_id: string;
  name: string;
  updated_at: string | null;
  last_device_label: string | null;
  item_count: number;
  source: "registry" | "legacy" | string;
};

type BusyAction =
  | "create"
  | "open"
  | "drive-connect"
  | "remote-refresh"
  | "restore"
  | `recent:${string}`
  | `delete:${string}`
  | null;

export function isDesktopVaultLauncherPage(): boolean {
  return new URLSearchParams(window.location.search).has("desktop-launcher");
}

export function DesktopVaultLauncher(): React.ReactNode {
  const [recent, setRecent] = useState<RecentVaultSummary[]>([]);
  const [name, setName] = useState("My Knowlet");
  const [parent, setParent] = useState("");
  const [preview, setPreview] = useState<NewVaultPreview | null>(null);
  const [busy, setBusy] = useState<BusyAction>(null);
  const [error, setError] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<RecentVaultSummary | null>(null);
  const [deleteLocalFiles, setDeleteLocalFiles] = useState(false);
  const [driveAccount, setDriveAccount] = useState<DriveAccountStatus | null>(null);
  const [remoteVaults, setRemoteVaults] = useState<RemoteVaultSummary[]>([]);
  const [remoteLoading, setRemoteLoading] = useState(false);
  const [restoreTarget, setRestoreTarget] = useState<RemoteVaultSummary | null>(null);
  const [restoreName, setRestoreName] = useState("");
  const [restoreParent, setRestoreParent] = useState("");
  const [restorePreview, setRestorePreview] = useState<NewVaultPreview | null>(null);
  const tauriAvailable = isTauri();

  const canAskPreview = parent.trim().length > 0 && name.trim().length > 0;
  const canAskRestorePreview = restoreParent.trim().length > 0 && restoreName.trim().length > 0;
  const switchingOverlayTitle = useMemo(() => {
    if (busy === "create") return `Opening ${name.trim() || "New Vault"}`;
    if (busy === "open") return "Opening selected Vault";
    if (busy === "restore") return `Restoring ${restoreTarget?.name ?? restoreName}`;
    if (busy?.startsWith("recent:")) {
      const path = busy.slice("recent:".length);
      return `Opening ${recent.find((vault) => vault.path === path)?.name ?? "Vault"}`;
    }
    return null;
  }, [busy, name, recent, restoreName, restoreTarget]);
  const createLabel = useMemo(() => {
    if (preview?.status === "existing_empty") return "Use Empty Folder";
    return "Create Vault";
  }, [preview]);

  const refreshRecent = useCallback(async () => {
    setError("");
    if (!tauriAvailable) return;
    try {
      setRecent(await invoke<RecentVaultSummary[]>("desktop_recent_vaults"));
    } catch (err) {
      setError(String(err));
    }
  }, [tauriAvailable]);

  useEffect(() => {
    if (!tauriAvailable) return;
    void refreshRecent();
  }, [refreshRecent, tauriAvailable]);

  const refreshRemoteVaults = useCallback(async () => {
    if (!tauriAvailable) return;
    setRemoteLoading(true);
    setError("");
    try {
      setRemoteVaults(await invoke<RemoteVaultSummary[]>("desktop_remote_vaults"));
    } catch (err) {
      setError(String(err));
    } finally {
      setRemoteLoading(false);
    }
  }, [tauriAvailable]);

  const refreshDriveAccount = useCallback(async () => {
    if (!tauriAvailable) return;
    setError("");
    try {
      const status = await invoke<DriveAccountStatus>("desktop_drive_account_status");
      setDriveAccount(status);
      if (status.connected) {
        await refreshRemoteVaults();
      }
    } catch (err) {
      setError(String(err));
    }
  }, [refreshRemoteVaults, tauriAvailable]);

  useEffect(() => {
    if (!tauriAvailable) return;
    void refreshDriveAccount();
  }, [refreshDriveAccount, tauriAvailable]);

  useEffect(() => {
    if (!tauriAvailable) {
      setPreview(null);
      return;
    }
    if (!canAskPreview) {
      setPreview(null);
      return;
    }
    let cancelled = false;
    const timer = window.setTimeout(() => {
      void invoke<NewVaultPreview>("desktop_preview_new_vault", { parent, name })
        .then((next) => {
          if (!cancelled) setPreview(next);
        })
        .catch((err: unknown) => {
          if (!cancelled) setError(String(err));
        });
    }, 120);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [canAskPreview, name, parent, tauriAvailable]);

  useEffect(() => {
    if (!tauriAvailable) {
      setRestorePreview(null);
      return;
    }
    if (!canAskRestorePreview) {
      setRestorePreview(null);
      return;
    }
    let cancelled = false;
    const timer = window.setTimeout(() => {
      void invoke<NewVaultPreview>("desktop_preview_new_vault", {
        parent: restoreParent,
        name: restoreName,
      })
        .then((next) => {
          if (!cancelled) setRestorePreview(next);
        })
        .catch((err: unknown) => {
          if (!cancelled) setError(String(err));
        });
    }, 120);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [canAskRestorePreview, restoreName, restoreParent, tauriAvailable]);

  async function chooseParent() {
    setError("");
    if (!tauriAvailable) {
      setError("Vault creation is available in the Knowlet desktop app.");
      return;
    }
    try {
      const selected = await invoke<string | null>("desktop_choose_vault_parent");
      if (selected) setParent(selected);
    } catch (err) {
      setError(String(err));
    }
  }

  async function openExisting() {
    setBusy("open");
    setError("");
    if (!tauriAvailable) {
      setError("Vault opening is available in the Knowlet desktop app.");
      setBusy(null);
      return;
    }
    try {
      await invoke("desktop_pick_existing_vault");
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(null);
    }
  }

  async function openRecent(path: string) {
    setBusy(`recent:${path}`);
    setError("");
    if (!tauriAvailable) {
      setError("Vault opening is available in the Knowlet desktop app.");
      setBusy(null);
      return;
    }
    try {
      await invoke("desktop_open_vault", { path });
    } catch (err) {
      // refreshRecent clears the error, so it must run before the error is
      // shown — the message carries the backend log tail.
      await refreshRecent();
      setError(String(err));
    } finally {
      setBusy(null);
    }
  }

  async function createVault() {
    if (!preview?.can_create) return;
    setBusy("create");
    setError("");
    if (!tauriAvailable) {
      setError("Vault creation is available in the Knowlet desktop app.");
      setBusy(null);
      return;
    }
    try {
      await invoke("desktop_create_vault", {
        parent,
        name,
        allowExistingEmpty: preview.requires_empty_dir_confirmation,
      });
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(null);
    }
  }

  async function connectDriveAccount() {
    setBusy("drive-connect");
    setError("");
    if (!tauriAvailable) {
      setError("Drive restore is available in the Knowlet desktop app.");
      setBusy(null);
      return;
    }
    try {
      const status = await invoke<DriveAccountStatus>("desktop_drive_connect");
      setDriveAccount(status);
      if (status.connected) {
        await refreshRemoteVaults();
      }
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(null);
    }
  }

  function openRestoreDialog(remote: RemoteVaultSummary) {
    setError("");
    setRestoreTarget(remote);
    setRestoreName(remote.name);
    setRestoreParent(parent.trim());
  }

  async function chooseRestoreParent() {
    setError("");
    if (!tauriAvailable) {
      setError("Drive restore is available in the Knowlet desktop app.");
      return;
    }
    try {
      const selected = await invoke<string | null>("desktop_choose_vault_parent");
      if (selected) setRestoreParent(selected);
    } catch (err) {
      setError(String(err));
    }
  }

  async function restoreRemoteVault() {
    if (!restoreTarget || !restorePreview?.can_create) return;
    setBusy("restore");
    setError("");
    if (!tauriAvailable) {
      setError("Drive restore is available in the Knowlet desktop app.");
      setBusy(null);
      return;
    }
    try {
      await invoke("desktop_restore_remote_vault", {
        parent: restoreParent,
        name: restoreName,
        vaultId: restoreTarget.vault_id,
        allowExistingEmpty: restorePreview.requires_empty_dir_confirmation,
      });
      setRestoreTarget(null);
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(null);
    }
  }

  function askDeleteVault(vault: RecentVaultSummary) {
    setError("");
    setDeleteTarget(vault);
    setDeleteLocalFiles(false);
  }

  async function confirmDeleteVault() {
    if (!deleteTarget) return;
    const path = deleteTarget.path;
    setBusy(`delete:${path}`);
    setError("");
    if (!tauriAvailable) {
      setError("Vault deletion is available in the Knowlet desktop app.");
      setBusy(null);
      return;
    }
    try {
      await invoke("desktop_delete_vault", {
        path,
        deleteLocalFiles,
      });
      setDeleteTarget(null);
      setDeleteLocalFiles(false);
      await refreshRecent();
    } catch (err) {
      setError(String(err));
    } finally {
      setBusy(null);
    }
  }

  const createDisabled = !preview?.can_create || busy !== null;
  const restoreDisabled = !restorePreview?.can_create || busy !== null;

  return (
    <main className="min-h-screen bg-[var(--bg)] text-[var(--ink)]">
      <div className="mx-auto grid min-h-screen w-full max-w-6xl grid-cols-[minmax(0,0.86fr)_minmax(340px,0.64fr)] gap-8 px-10 py-9">
        <section className="flex min-h-0 flex-col">
          <div className="mb-7 flex items-center gap-3">
            <div className="grid size-11 place-items-center rounded-xl border border-[var(--line)] bg-[var(--panel)]">
              <HardDrive className="size-5 text-[var(--accent-2)]" />
            </div>
            <div>
              <h1 className="text-2xl font-semibold tracking-normal">Choose a Vault</h1>
              <p className="mt-1 text-sm text-[var(--ink-soft)]">
                Open an existing knowledge base, or create a new folder for one.
              </p>
            </div>
          </div>

          <div
            className="rounded-lg border border-[var(--line)] bg-[var(--panel)]"
            data-testid="desktop-recent-vaults-panel"
          >
            <div className="flex items-center justify-between border-b border-[var(--line)] px-4 py-3">
              <div className="text-sm font-medium">Recent Vaults</div>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                onClick={refreshRecent}
                title="Refresh recent vaults"
              >
                <RefreshCw className="size-4" />
              </Button>
            </div>
            <div className="max-h-[440px] overflow-auto p-2">
              {recent.length === 0 ? (
                <div className="px-3 py-12 text-center text-sm text-[var(--ink-soft)]">
                  No recent vaults yet.
                </div>
              ) : (
                recent.map((vault) => (
                  <div
                    key={vault.path}
                    className="group flex w-full items-center gap-2 rounded-md px-2 py-2 transition hover:bg-[var(--accent-tint)]"
                  >
                    <button
                      type="button"
                      className="flex min-w-0 flex-1 items-center gap-3 rounded-md px-1 py-1 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring)]"
                      onClick={() => void openRecent(vault.path)}
                      disabled={busy !== null}
                    >
                      <FolderOpen className="size-4 shrink-0 text-[var(--accent-2)]" />
                      <span className="min-w-0 flex-1">
                        <span className="block truncate text-sm font-medium">{vault.name}</span>
                        <span className="block truncate text-xs text-[var(--ink-soft)]">
                          {vault.parent}
                        </span>
                      </span>
                      {busy === `recent:${vault.path}` && (
                        <span className="text-xs text-[var(--ink-soft)]">Opening...</span>
                      )}
                    </button>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon-sm"
                      className="opacity-70 transition group-hover:opacity-100"
                      onClick={() => askDeleteVault(vault)}
                      disabled={busy !== null}
                      title="Remove vault from this list"
                      aria-label={`Remove ${vault.name}`}
                      data-testid="desktop-delete-vault"
                    >
                      <Trash2 className="size-4" />
                    </Button>
                  </div>
                ))
              )}
            </div>
          </div>
        </section>

        <aside className="flex min-h-0 flex-col gap-4">
          <div className="rounded-lg border border-[var(--line)] bg-[var(--card-paper)] p-4">
            <div className="mb-4 flex items-center gap-2">
              <Plus className="size-4 text-[var(--accent-2)]" />
              <h2 className="text-base font-semibold">Create New Vault</h2>
            </div>

            <label className="mb-3 block">
              <span className="mb-1.5 block text-xs font-medium text-[var(--ink-soft)]">
                Vault name
              </span>
              <Input
                value={name}
                onChange={(event) => setName(event.target.value)}
                placeholder="Research Notes"
              />
            </label>

            <label className="mb-3 block">
              <span className="mb-1.5 block text-xs font-medium text-[var(--ink-soft)]">
                Location
              </span>
              <div className="flex gap-2">
                <Input
                  value={parent}
                  onChange={(event) => setParent(event.target.value)}
                  placeholder="/Users/you/Documents"
                />
                <Button type="button" variant="outline" onClick={chooseParent}>
                  Choose
                </Button>
              </div>
            </label>

            {preview && (
              <div
                className={[
                  "mb-4 rounded-md border px-3 py-2 text-xs leading-relaxed",
                  preview.can_create
                    ? "border-[var(--line)] bg-[var(--accent-tint)] text-[var(--ink)]"
                    : "border-[var(--warn)]/40 bg-[var(--panel)] text-[var(--ink)]",
                ].join(" ")}
              >
                <div>{preview.message}</div>
                {preview.suggested_name && (
                  <button
                    type="button"
                    className="mt-2 font-medium text-[var(--accent-2)] underline-offset-4 hover:underline"
                    onClick={() => setName(preview.suggested_name ?? name)}
                  >
                    Use "{preview.suggested_name}" instead
                  </button>
                )}
              </div>
            )}

            <Button
              type="button"
              className="w-full"
              disabled={createDisabled}
              onClick={() => void createVault()}
            >
              {busy === "create" ? "Creating..." : createLabel}
            </Button>
          </div>

          <div className="rounded-lg border border-[var(--line)] bg-[var(--panel)] p-4">
            <div className="mb-3 flex items-center gap-2">
              <FolderOpen className="size-4 text-[var(--accent-2)]" />
              <h2 className="text-base font-semibold">Open Existing Vault</h2>
            </div>
            <p className="mb-4 text-sm text-[var(--ink-soft)]">
              Select a folder that already contains a Knowlet `.knowlet` directory.
            </p>
            <Button
              type="button"
              variant="outline"
              className="w-full"
              onClick={() => void openExisting()}
              disabled={busy !== null}
            >
              {busy === "open" ? "Opening..." : "Choose Folder"}
            </Button>
          </div>

          <div
            className="rounded-lg border border-[var(--line)] bg-[var(--panel)] p-4"
            data-testid="desktop-remote-vaults-panel"
          >
            <div className="mb-3 flex items-center gap-2">
              <Cloud className="size-4 text-[var(--accent-2)]" />
              <h2 className="text-base font-semibold">Restore from Drive</h2>
            </div>
            {!driveAccount?.connected ? (
              <>
                <p className="mb-4 text-sm text-[var(--ink-soft)]">
                  Connect the same Google Drive account to find Vaults already synced by another
                  device.
                </p>
                <Button
                  type="button"
                  variant="outline"
                  className="w-full"
                  onClick={() => void connectDriveAccount()}
                  disabled={busy !== null}
                >
                  {busy === "drive-connect" ? "Connecting..." : "Connect Drive"}
                </Button>
              </>
            ) : (
              <>
                <div className="mb-3 flex items-center justify-between gap-3 text-xs text-[var(--ink-soft)]">
                  <span>Connected as {driveAccount.user_email}</span>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-sm"
                    onClick={() => void refreshRemoteVaults()}
                    disabled={busy !== null || remoteLoading}
                    title="Refresh remote Vaults"
                  >
                    {remoteLoading || busy === "remote-refresh" ? (
                      <Loader2 className="size-4 animate-spin" />
                    ) : (
                      <RefreshCw className="size-4" />
                    )}
                  </Button>
                </div>
                <div className="space-y-2">
                  {remoteLoading && remoteVaults.length === 0 ? (
                    <div className="rounded-md border border-[var(--line)] bg-[var(--card-paper)] px-3 py-4 text-sm text-[var(--ink-soft)]">
                      Looking for remote Vaults...
                    </div>
                  ) : remoteVaults.length === 0 ? (
                    <div className="rounded-md border border-[var(--line)] bg-[var(--card-paper)] px-3 py-4 text-sm text-[var(--ink-soft)]">
                      No remote Vaults found for this Drive account.
                    </div>
                  ) : (
                    remoteVaults.map((remote) => (
                      <div
                        key={remote.vault_id}
                        className="rounded-md border border-[var(--line)] bg-[var(--card-paper)] p-3"
                      >
                        <div className="flex items-start justify-between gap-3">
                          <div className="min-w-0">
                            <div className="truncate text-sm font-medium">{remote.name}</div>
                            <div className="mt-1 text-xs text-[var(--ink-soft)]">
                              {remote.item_count} synced items
                              {remote.updated_at ? ` · ${remote.updated_at}` : ""}
                            </div>
                            {remote.source === "legacy" && (
                              <div className="mt-1 text-xs text-[var(--ink-soft)]">
                                Found from older sync files.
                              </div>
                            )}
                          </div>
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            onClick={() => openRestoreDialog(remote)}
                            disabled={busy !== null}
                            aria-label={`Restore ${remote.name}`}
                          >
                            <Download className="size-3.5" />
                            Restore
                          </Button>
                        </div>
                      </div>
                    ))
                  )}
                </div>
              </>
            )}
          </div>

          {error && (
            <div
              role="alert"
              className="max-h-64 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-[var(--danger)]/40 bg-[var(--panel)] px-3 py-2 text-sm text-[var(--ink)]"
            >
              {error}
            </div>
          )}

          {preview?.can_create && (
            <div className="mt-auto flex items-center gap-2 text-xs text-[var(--ink-soft)]">
              <CheckCircle2 className="size-3.5 text-[var(--good)]" />
              <span>Vault name and location are ready.</span>
            </div>
          )}
        </aside>
      </div>

      {deleteTarget && (
        <div className="fixed inset-0 z-50 grid place-items-center bg-black/30 px-4">
          <div
            className="w-full max-w-md rounded-lg border border-[var(--line)] bg-[var(--panel)] p-4 shadow-xl"
            role="dialog"
            aria-modal="true"
            aria-labelledby="delete-vault-title"
            data-testid="desktop-delete-vault-dialog"
          >
            <div className="mb-3 flex items-start justify-between gap-3">
              <div className="flex items-center gap-2">
                <AlertTriangle className="size-4 text-[var(--warn)]" />
                <h2 id="delete-vault-title" className="text-base font-semibold">
                  Remove Vault
                </h2>
              </div>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                onClick={() => setDeleteTarget(null)}
                disabled={busy !== null}
                aria-label="Cancel"
              >
                <X className="size-4" />
              </Button>
            </div>

            <p className="text-sm text-[var(--ink-soft)]">
              By default, Knowlet only forgets this vault on this device. Your local folder stays
              where it is.
            </p>
            <div className="mt-3 rounded-md border border-[var(--line)] bg-[var(--card-paper)] px-3 py-2">
              <div className="truncate text-sm font-medium">{deleteTarget.name}</div>
              <div className="truncate text-xs text-[var(--ink-soft)]">{deleteTarget.path}</div>
            </div>

            <label className="mt-4 flex items-start gap-2 text-sm">
              <input
                type="checkbox"
                className="mt-1"
                checked={deleteLocalFiles}
                onChange={(event) => setDeleteLocalFiles(event.target.checked)}
                disabled={busy !== null}
                data-testid="desktop-delete-local-files"
              />
              <span>
                <span className="block font-medium">Also move the local folder to Trash</span>
                <span className="block text-xs text-[var(--ink-soft)]">
                  Cloud sync data is kept. This only affects files on this Mac.
                </span>
              </span>
            </label>

            <div className="mt-5 flex justify-end gap-2">
              <Button
                type="button"
                variant="ghost"
                onClick={() => setDeleteTarget(null)}
                disabled={busy !== null}
              >
                Cancel
              </Button>
              <Button
                type="button"
                variant={deleteLocalFiles ? "destructive" : "default"}
                onClick={() => void confirmDeleteVault()}
                disabled={busy !== null}
                data-testid="desktop-delete-vault-confirm"
              >
                {busy === `delete:${deleteTarget.path}`
                  ? "Removing..."
                  : deleteLocalFiles
                    ? "Move to Trash"
                    : "Remove from List"}
              </Button>
            </div>
          </div>
        </div>
      )}

      {restoreTarget && (
        <div className="fixed inset-0 z-50 grid place-items-center bg-black/30 px-4">
          <div
            className="w-full max-w-lg rounded-lg border border-[var(--line)] bg-[var(--panel)] p-4 shadow-xl"
            role="dialog"
            aria-modal="true"
            aria-labelledby="restore-vault-title"
            data-testid="desktop-restore-vault-dialog"
          >
            <div className="mb-3 flex items-start justify-between gap-3">
              <div className="flex items-center gap-2">
                <Cloud className="size-4 text-[var(--accent-2)]" />
                <h2 id="restore-vault-title" className="text-base font-semibold">
                  Restore {restoreTarget.name}
                </h2>
              </div>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                onClick={() => setRestoreTarget(null)}
                disabled={busy !== null}
                aria-label="Cancel"
              >
                <X className="size-4" />
              </Button>
            </div>

            <p className="text-sm text-[var(--ink-soft)]">
              Knowlet will bind this local folder to the selected remote Vault identity before
              pulling its Drive data.
            </p>

            <label className="mt-4 block">
              <span className="mb-1.5 block text-xs font-medium text-[var(--ink-soft)]">
                Local folder name
              </span>
              <Input
                value={restoreName}
                onChange={(event) => setRestoreName(event.target.value)}
                disabled={busy !== null}
              />
            </label>

            <label className="mt-3 block">
              <span className="mb-1.5 block text-xs font-medium text-[var(--ink-soft)]">
                Location
              </span>
              <div className="flex gap-2">
                <Input
                  value={restoreParent}
                  onChange={(event) => setRestoreParent(event.target.value)}
                  placeholder="/Users/you/Documents"
                  disabled={busy !== null}
                />
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => void chooseRestoreParent()}
                  disabled={busy !== null}
                >
                  Choose Location
                </Button>
              </div>
            </label>

            {restorePreview && (
              <div
                className={[
                  "mt-4 rounded-md border px-3 py-2 text-xs leading-relaxed",
                  restorePreview.can_create
                    ? "border-[var(--line)] bg-[var(--accent-tint)] text-[var(--ink)]"
                    : "border-[var(--warn)]/40 bg-[var(--panel)] text-[var(--ink)]",
                ].join(" ")}
              >
                {restorePreview.message}
              </div>
            )}

            <div className="mt-5 flex justify-end gap-2">
              <Button
                type="button"
                variant="ghost"
                onClick={() => setRestoreTarget(null)}
                disabled={busy !== null}
              >
                Cancel
              </Button>
              <Button
                type="button"
                onClick={() => void restoreRemoteVault()}
                disabled={restoreDisabled}
              >
                {busy === "restore" ? "Restoring..." : "Restore and Open"}
              </Button>
            </div>
          </div>
        </div>
      )}

      {switchingOverlayTitle && (
        <VaultSwitchOverlay title={switchingOverlayTitle} />
      )}
    </main>
  );
}

function VaultSwitchOverlay({ title }: { title: string }) {
  return (
    <div
      className="fixed inset-0 z-50 grid place-items-center bg-black/20 px-4 backdrop-blur-[2px]"
      data-testid="desktop-vault-switch-overlay"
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
          <div className="text-base font-semibold">{title}</div>
          <div className="mt-1 text-sm text-[var(--ink-soft)]">
            Starting the local backend and checking the vault before switching.
          </div>
        </div>
      </div>
    </div>
  );
}
