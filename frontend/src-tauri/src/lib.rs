pub mod backend;
pub mod backend_port;
pub mod recent_vaults;
pub mod vault_language;

use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{sync_channel, SyncSender};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::Duration;

use backend::{
    create_vault_dir, delete_vault_local_files, initialize_vault_layout, preview_new_vault,
    repo_root_from_manifest, resolve_backend_program, resolve_frontend_dist, run_backend_command,
    validate_vault_dir, BackendProcess, CliLifetime, NewVaultPreview, BACKEND_BIN_ENV, VAULT_ENV,
};
use backend_port::{load_preferred_port, save_preferred_port, should_persist_port};
use recent_vaults::{forget_recent_vault, load_valid_recent_vaults, record_recent_vault};
use vault_language::recent_vault_ui_language;
use serde::{Deserialize, Serialize};
use tauri::menu::{Menu, MenuItem, Submenu};
use tauri::webview::PageLoadEvent;
use tauri::{Emitter, Manager, WebviewUrl, WebviewWindowBuilder};
#[cfg(any(target_os = "macos", windows, target_os = "linux"))]
use tauri_plugin_window_state::{StateFlags, WindowExt};

const WINDOW_MAIN: &str = "main";
const WINDOW_VAULT_LAUNCHER: &str = "vault-launcher";
const VAULT_LAUNCHER_URL: &str = "index.html?desktop-launcher=1";
const MENU_MANAGE_VAULTS: &str = "manage-vaults";
const MENU_NEW_VAULT: &str = "new-vault";
const MENU_OPEN_VAULT: &str = "open-vault";
const MENU_OPEN_RECENT_VAULT: &str = "open-recent-vault";
const MENU_OPEN_RECENT_VAULT_EMPTY: &str = "open-recent-vault-empty";
/// Followed by the vault's absolute path, so a click opens exactly the entry
/// it was built for even if the recent list changed since.
const MENU_OPEN_RECENT_VAULT_PREFIX: &str = "open-recent-vault:";
const MENU_DIGEST: &str = "digest";
const MENU_OPEN_DIGEST: &str = "open-digest";
const MENU_PULL_DIGEST: &str = "pull-digest";
const MENU_DIGEST_STATUS: &str = "digest-status";
const DIGEST_STATUS_IDLE: &str = "idle";
const EVENT_OPEN_DIGEST: &str = "knowlet-open-digest";
const EVENT_PULL_DIGEST: &str = "knowlet-pull-digest";
const EVENT_VAULT_SWITCH_START: &str = "knowlet-vault-switch-start";
const EVENT_VAULT_SWITCH_END: &str = "knowlet-vault-switch-end";
const DESKTOP_DATA_SCOPE_ENV: &str = "KNOWLET_DESKTOP_DATA_SCOPE";
const RECENT_VAULTS_FILENAME: &str = "recent-vaults.json";
const BACKEND_PORT_FILENAME: &str = "backend-port.json";
const WINDOW_STATE_FILENAME: &str = ".window-state.json";
const DRIVE_ACCOUNT_VAULT_DIR: &str = "drive-account-vault";
/// A new window stays hidden until its first page load finishes; a load that
/// fails or hangs must still not leave the app without a visible window.
const WINDOW_REVEAL_FALLBACK: Duration = Duration::from_secs(3);
/// How long a vault switch waits for the open window to finish its pending
/// saves before stopping the backend those saves go to.
const VAULT_SWITCH_SETTLE_TIMEOUT: Duration = Duration::from_secs(6);

struct DesktopState {
    backend: Mutex<Option<BackendProcess>>,
    // Vault switches and deletes run on worker threads; this serializes them so
    // two backends never start for the same vault. Lock order: this before
    // `backend`, and never held by main-thread code.
    vault_switch: Mutex<()>,
    // Set while a vault switch waits for the main window to report that its
    // pending saves have landed (`desktop_vault_switch_ready`).
    switch_settled: Mutex<Option<SyncSender<()>>>,
    // Last status the main window reported; the page only reports changes,
    // so a rebuilt menu must not fall back to "Idle".
    digest_status: Mutex<String>,
}

enum StartupWindow<B> {
    Main(B),
    Launcher { error: Option<String> },
}

#[derive(Serialize)]
struct DesktopStatus {
    backend_url: String,
    vault: String,
}

#[derive(Serialize)]
struct RecentVaultSummary {
    name: String,
    parent: String,
    path: String,
}

#[derive(Serialize)]
struct DeleteVaultResult {
    path: String,
    removed_record: bool,
    deleted_local_files: bool,
}

#[derive(Serialize)]
struct DriveAccountStatus {
    connected: bool,
    user_email: Option<String>,
    user_display_name: Option<String>,
}

#[derive(Serialize, Deserialize)]
struct RemoteVaultSummary {
    vault_id: String,
    name: String,
    updated_at: Option<String>,
    last_device_label: Option<String>,
    item_count: usize,
    source: String,
}

#[derive(Deserialize)]
struct SyncCredentialsFile {
    user_email: Option<String>,
    user_display_name: Option<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum DesktopDataScope {
    Production,
    Test,
}

#[derive(Clone, Serialize)]
struct VaultSwitchEvent {
    vault_name: String,
    vault: String,
}

#[tauri::command]
fn desktop_status(state: tauri::State<'_, DesktopState>) -> Result<DesktopStatus, String> {
    let backend = state
        .backend
        .lock()
        .map_err(|_| "desktop backend state lock poisoned".to_string())?;
    let backend = backend
        .as_ref()
        .ok_or_else(|| "knowlet backend is not running".to_string())?;
    Ok(DesktopStatus {
        backend_url: backend.url.clone(),
        vault: backend.vault.display().to_string(),
    })
}

#[tauri::command]
fn desktop_set_digest_status(
    app: tauri::AppHandle,
    state: tauri::State<'_, DesktopState>,
    status: String,
) -> Result<(), String> {
    state
        .digest_status
        .lock()
        .unwrap_or_else(PoisonError::into_inner)
        .clone_from(&status);
    update_digest_menu_status(&app, &status)
}

/// The main window calls this after a vault-switch-start event once its
/// pending saves have landed; the switch then stops the backend they go to.
#[tauri::command]
fn desktop_vault_switch_ready(state: tauri::State<'_, DesktopState>) {
    if let Some(settled) = state
        .switch_settled
        .lock()
        .unwrap_or_else(PoisonError::into_inner)
        .take()
    {
        let _ = settled.try_send(());
    }
}

#[tauri::command]
fn desktop_recent_vaults(app: tauri::AppHandle) -> Vec<RecentVaultSummary> {
    recent_vaults_path(&app)
        .map(|path| load_valid_recent_vaults(&path))
        .unwrap_or_default()
        .iter()
        .map(|path| recent_vault_summary(path))
        .collect()
}

/// The launcher has no backend to ask for the UI language, so it takes the
/// language of the vault the app would reopen. `None` = unknown, and the
/// launcher uses the system language.
#[tauri::command]
fn desktop_ui_language(app: tauri::AppHandle) -> Option<String> {
    recent_vault_ui_language(&recent_vaults_path(&app).ok()?)
}

#[tauri::command]
fn desktop_choose_vault_parent() -> Option<String> {
    rfd::FileDialog::new()
        .set_title("Choose where to create the Knowlet vault")
        .pick_folder()
        .map(|path| path.display().to_string())
}

#[tauri::command]
async fn desktop_pick_existing_vault(
    app: tauri::AppHandle,
) -> Result<Option<DesktopStatus>, String> {
    run_blocking(move || {
        let Some(path) = pick_vault_folder() else {
            return Ok(None);
        };
        let vault = validate_vault_dir(&path)?;
        switch_to_vault(&app, vault).map(Some)
    })
    .await
}

#[tauri::command]
fn desktop_preview_new_vault(parent: String, name: String) -> NewVaultPreview {
    preview_new_vault(Path::new(&parent), &name)
}

#[tauri::command]
async fn desktop_create_vault(
    app: tauri::AppHandle,
    parent: String,
    name: String,
    allow_existing_empty: bool,
) -> Result<DesktopStatus, String> {
    run_blocking(move || {
        let vault = create_vault_dir(Path::new(&parent), &name, allow_existing_empty)?;
        switch_to_vault(&app, vault)
    })
    .await
}

#[tauri::command]
async fn desktop_open_vault(app: tauri::AppHandle, path: String) -> Result<DesktopStatus, String> {
    run_blocking(move || {
        let vault = validate_vault_dir(Path::new(&path))?;
        switch_to_vault(&app, vault)
    })
    .await
}

#[tauri::command]
async fn desktop_delete_vault(
    app: tauri::AppHandle,
    path: String,
    delete_local_files: bool,
) -> Result<DeleteVaultResult, String> {
    run_blocking(move || delete_vault(&app, &path, delete_local_files)).await
}

fn delete_vault(
    app: &tauri::AppHandle,
    path: &str,
    delete_local_files: bool,
) -> Result<DeleteVaultResult, String> {
    let state = app.state::<DesktopState>();
    let _switching = state
        .vault_switch
        .lock()
        .map_err(|_| "desktop vault switch lock poisoned".to_string())?;
    let requested = PathBuf::from(path);
    let vault = if delete_local_files {
        validate_vault_dir(&requested)?
    } else if requested.exists() {
        validate_vault_dir(&requested)?
    } else {
        requested
    };

    if delete_local_files {
        let running = {
            let mut backend = state
                .backend
                .lock()
                .map_err(|_| "desktop backend state lock poisoned".to_string())?;
            if backend.as_ref().map(|backend| &backend.vault) == Some(&vault) {
                backend.take()
            } else {
                None
            }
        };
        if let Some(mut running) = running {
            if let Some(window) = app.get_webview_window(WINDOW_MAIN) {
                let _ = window.close();
            }
            // The whole backend process tree must be gone before its vault
            // moves to the trash, or it keeps writing into the trashed folder.
            running.stop();
        }
        delete_vault_local_files(&vault)?;
    }

    let removed_record = recent_vaults_path(app)
        .and_then(|store| forget_recent_vault(&store, &vault))
        .unwrap_or(false);
    refresh_desktop_menu(app)?;
    Ok(DeleteVaultResult {
        path: vault.display().to_string(),
        removed_record,
        deleted_local_files: delete_local_files,
    })
}

#[tauri::command]
fn desktop_drive_account_status(app: tauri::AppHandle) -> Result<DriveAccountStatus, String> {
    drive_account_status(&app)
}

#[tauri::command]
async fn desktop_drive_connect(app: tauri::AppHandle) -> Result<DriveAccountStatus, String> {
    run_blocking(move || {
        let account_vault = ensure_drive_account_vault(&app)?;
        // Waits for the user to finish OAuth in the browser (bounded by the
        // backend's own consent timeout). Pointless once the app has quit.
        run_backend_cli(
            &account_vault,
            &["sync".to_string(), "connect".to_string()],
            CliLifetime::StopWithDesktop,
        )?;
        drive_account_status(&app)
    })
    .await
}

#[tauri::command]
async fn desktop_remote_vaults(app: tauri::AppHandle) -> Result<Vec<RemoteVaultSummary>, String> {
    run_blocking(move || {
        let account_vault = ensure_drive_account_vault(&app)?;
        let out = run_backend_cli(
            &account_vault,
            &[
                "sync".to_string(),
                "vaults".to_string(),
                "--json".to_string(),
            ],
            CliLifetime::StopWithDesktop,
        )?;
        serde_json::from_str(out.trim())
            .map_err(|err| format!("failed to parse remote vault list: {err}"))
    })
    .await
}

#[tauri::command]
async fn desktop_restore_remote_vault(
    app: tauri::AppHandle,
    parent: String,
    name: String,
    vault_id: String,
    allow_existing_empty: bool,
) -> Result<DesktopStatus, String> {
    run_blocking(move || {
        let preview = preview_new_vault(Path::new(&parent), &name);
        if !preview.can_create {
            return Err(preview.message);
        }
        if preview.requires_empty_dir_confirmation && !allow_existing_empty {
            return Err(format!(
                "target folder already exists and is empty: {}",
                preview.target
            ));
        }
        let account_vault = ensure_drive_account_vault(&app)?;
        run_backend_cli(
            &account_vault,
            &[
                "sync".to_string(),
                "restore-vault".to_string(),
                "--remote-vault-id".to_string(),
                vault_id,
                "--to".to_string(),
                preview.target.clone(),
                "--json".to_string(),
            ],
            // Stopping mid-download would leave a half-filled vault folder.
            CliLifetime::RunToCompletion,
        )?;
        switch_to_vault(&app, PathBuf::from(preview.target))
    })
    .await
}

/// Synchronous Tauri commands and menu handlers run on the main thread, where
/// a backend start (health wait up to 30s) or a Drive call would freeze every
/// window and menu. Blocking work runs on the blocking pool instead.
async fn run_blocking<T, F>(task: F) -> Result<T, String>
where
    F: FnOnce() -> Result<T, String> + Send + 'static,
    T: Send + 'static,
{
    tauri::async_runtime::spawn_blocking(task)
        .await
        .map_err(|err| format!("desktop task failed: {err}"))?
}

fn spawn_menu_task(
    app: &tauri::AppHandle,
    error_title: &'static str,
    task: impl FnOnce(&tauri::AppHandle) -> Result<(), String> + Send + 'static,
) {
    let app = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        if let Err(err) = task(&app) {
            show_desktop_error(error_title, &err);
        }
    });
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app = tauri::Builder::default()
        .plugin(
            tauri_plugin_window_state::Builder::new()
                .with_state_flags(desktop_window_state_flags())
                .with_filename(desktop_window_state_filename())
                // Both windows restore their state themselves, once, while
                // still hidden (build_desktop_window). A second restore here
                // queued a second macOS zoom, and zooms toggle.
                .skip_initial_state(WINDOW_MAIN)
                .skip_initial_state(WINDOW_VAULT_LAUNCHER)
                .build(),
        )
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_process::init())
        .plugin(tauri_plugin_opener::init())
        .menu(build_initial_desktop_menu)
        .on_menu_event(|app, event| {
            if event.id() == MENU_MANAGE_VAULTS {
                if let Err(err) = show_vault_launcher(app) {
                    show_desktop_error("Knowlet could not open the vault launcher", &err);
                }
            } else if event.id() == MENU_NEW_VAULT {
                if let Err(err) = show_vault_launcher(app) {
                    show_desktop_error("Knowlet could not open the vault launcher", &err);
                }
            } else if event.id() == MENU_OPEN_VAULT {
                spawn_menu_task(
                    app,
                    "Knowlet could not open that vault",
                    open_vault_from_menu,
                );
            } else if let Some(vault) = parse_open_recent_vault_menu_id(event.id().as_ref()) {
                spawn_menu_task(
                    app,
                    "Knowlet could not open that recent vault",
                    move |app| open_recent_vault_from_menu(app, &vault),
                );
            } else if event.id() == MENU_OPEN_DIGEST {
                emit_to_main_window(app, EVENT_OPEN_DIGEST);
            } else if event.id() == MENU_PULL_DIGEST {
                emit_to_main_window(app, EVENT_PULL_DIGEST);
            }
        })
        .on_window_event(|window, event| {
            #[cfg(target_os = "macos")]
            handle_macos_window_event(window, event);
        })
        .manage(DesktopState {
            backend: Mutex::new(None),
            vault_switch: Mutex::new(()),
            switch_settled: Mutex::new(None),
            digest_status: Mutex::new(DIGEST_STATUS_IDLE.to_string()),
        })
        .invoke_handler(tauri::generate_handler![
            desktop_status,
            desktop_set_digest_status,
            desktop_vault_switch_ready,
            desktop_recent_vaults,
            desktop_ui_language,
            desktop_choose_vault_parent,
            desktop_pick_existing_vault,
            desktop_preview_new_vault,
            desktop_create_vault,
            desktop_open_vault,
            desktop_delete_vault,
            desktop_drive_account_status,
            desktop_drive_connect,
            desktop_remote_vaults,
            desktop_restore_remote_vault
        ])
        .setup(|app| {
            let recent_vaults_path = app
                .path()
                .app_config_dir()
                .map_err(|err| format!("failed to resolve desktop config directory: {err}"))?
                .join(recent_vaults_filename());
            let backend_port_path = backend_port_path(app.handle())?;
            let preferred_port = load_preferred_port(&backend_port_path);

            let startup_vault =
                resolve_startup_vault(std::env::var_os(VAULT_ENV), &recent_vaults_path).map_err(
                    |err| {
                        show_startup_error(&err);
                        err
                    },
                )?;
            let startup_window = plan_startup_window(startup_vault, |vault| {
                let current_exe = std::env::current_exe()
                    .map_err(|err| format!("failed to resolve current executable: {err}"))?;
                let dev_frontend_dist = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../dist");
                let frontend_dist = resolve_frontend_dist(&current_exe, &dev_frontend_dist)?;
                BackendProcess::start(vault, frontend_dist, preferred_port, Some(&recent_vaults_path))
            });
            match startup_window {
                StartupWindow::Main(backend) => {
                    remember_backend_port(&backend_port_path, preferred_port, backend.port, None);
                    let url = backend.url.clone();
                    *app.state::<DesktopState>()
                        .backend
                        .lock()
                        .map_err(|_| "desktop backend state lock poisoned".to_string())? =
                        Some(backend);
                    open_main_window(app.handle(), &url).map_err(|err| {
                        show_startup_error(&err);
                        err
                    })?;
                }
                StartupWindow::Launcher { error } => {
                    if let Some(err) = error {
                        show_desktop_error("Knowlet could not open the last vault", &err);
                    }
                    show_vault_launcher(app.handle()).map_err(|err| {
                        show_startup_error(&err);
                        err
                    })?;
                }
            }

            refresh_desktop_menu(app.handle()).map_err(|err| {
                show_startup_error(&err);
                err
            })?;

            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building Knowlet desktop");

    app.run(|app, event| {
        if matches!(event, tauri::RunEvent::Exit) {
            // Managed state is not dropped on exit; stop the backend tree
            // explicitly instead of leaving it to the parent-pid watchdog.
            stop_running_backend(app);
        }
        #[cfg(target_os = "macos")]
        handle_macos_run_event(app, event);
    });
}

/// A vault that fails to start must not abort the app: the launcher is the
/// only place the user can pick another vault or remove the broken one.
fn plan_startup_window<B>(
    vault: Option<PathBuf>,
    start: impl FnOnce(PathBuf) -> Result<B, String>,
) -> StartupWindow<B> {
    match vault {
        None => StartupWindow::Launcher { error: None },
        Some(vault) => match start(vault) {
            Ok(backend) => StartupWindow::Main(backend),
            Err(err) => StartupWindow::Launcher { error: Some(err) },
        },
    }
}

fn stop_running_backend<R: tauri::Runtime>(app: &tauri::AppHandle<R>) {
    let running = app
        .state::<DesktopState>()
        .backend
        .lock()
        .unwrap_or_else(PoisonError::into_inner)
        .take();
    if let Some(mut backend) = running {
        backend.stop();
    }
}

fn pick_vault_folder() -> Option<PathBuf> {
    rfd::FileDialog::new()
        .set_title("Choose a Knowlet vault")
        .pick_folder()
}

fn show_startup_error(message: &str) {
    show_desktop_error("Knowlet could not start", message);
}

fn show_desktop_error(title: &str, message: &str) {
    let _ = rfd::MessageDialog::new()
        .set_title(title)
        .set_description(message)
        .set_level(rfd::MessageLevel::Error)
        .show();
}

#[cfg(target_os = "macos")]
fn handle_macos_window_event<R: tauri::Runtime>(
    window: &tauri::Window<R>,
    event: &tauri::WindowEvent,
) {
    if let tauri::WindowEvent::CloseRequested { api, .. } = event {
        if should_hide_instead_of_close(window.label()) {
            api.prevent_close();
            let _ = window.hide();
        }
    }
}

#[cfg(target_os = "macos")]
fn handle_macos_run_event<R: tauri::Runtime>(app: &tauri::AppHandle<R>, event: tauri::RunEvent) {
    if let tauri::RunEvent::Reopen {
        has_visible_windows,
        ..
    } = event
    {
        if should_show_main_window_on_reopen(has_visible_windows) {
            let _ = show_primary_window(app);
        }
    }
}

fn show_primary_window<R: tauri::Runtime>(app: &tauri::AppHandle<R>) -> Result<(), String> {
    let state = app.state::<DesktopState>();
    let has_backend = state
        .backend
        .lock()
        .map_err(|_| "desktop backend state lock poisoned".to_string())?
        .is_some();
    if has_backend {
        show_main_window(app)
    } else {
        show_vault_launcher(app)
    }
}

fn show_main_window<R: tauri::Runtime>(app: &tauri::AppHandle<R>) -> Result<(), String> {
    let window = app
        .get_webview_window(WINDOW_MAIN)
        .ok_or_else(|| "Knowlet main window is not available".to_string())?;
    show_and_focus_window(&window, "Knowlet window")
}

#[cfg(any(target_os = "macos", windows, target_os = "linux"))]
fn desktop_window_state_flags() -> StateFlags {
    StateFlags::SIZE | StateFlags::POSITION | StateFlags::MAXIMIZED | StateFlags::FULLSCREEN
}

fn desktop_data_scope() -> DesktopDataScope {
    match std::env::var(DESKTOP_DATA_SCOPE_ENV) {
        Ok(value) if value.eq_ignore_ascii_case("prod") => DesktopDataScope::Production,
        Ok(value) if value.eq_ignore_ascii_case("production") => DesktopDataScope::Production,
        Ok(value) if value.eq_ignore_ascii_case("test") => DesktopDataScope::Test,
        Ok(value) if value.eq_ignore_ascii_case("dev") => DesktopDataScope::Test,
        Ok(value) if value.eq_ignore_ascii_case("development") => DesktopDataScope::Test,
        _ if cfg!(debug_assertions) => DesktopDataScope::Test,
        _ => DesktopDataScope::Production,
    }
}

fn recent_vaults_filename() -> String {
    scoped_desktop_state_filename(RECENT_VAULTS_FILENAME, desktop_data_scope())
}

fn desktop_window_state_filename() -> String {
    desktop_window_state_filename_for_scope(desktop_data_scope())
}

fn desktop_window_state_filename_for_scope(scope: DesktopDataScope) -> String {
    scoped_desktop_state_filename(WINDOW_STATE_FILENAME, scope)
}

fn scoped_desktop_state_filename(filename: &str, scope: DesktopDataScope) -> String {
    if scope == DesktopDataScope::Production {
        return filename.to_string();
    }
    let path = Path::new(filename);
    let stem = path.file_stem().and_then(|value| value.to_str());
    let extension = path.extension().and_then(|value| value.to_str());
    match (stem, extension) {
        (Some(stem), Some(extension)) => format!("{stem}.test.{extension}"),
        (Some(stem), None) => format!("{stem}.test"),
        _ => format!("{filename}.test"),
    }
}

fn restore_desktop_window_state<R: tauri::Runtime>(
    window: &tauri::WebviewWindow<R>,
) -> Result<(), String> {
    #[cfg(any(target_os = "macos", windows, target_os = "linux"))]
    {
        window
            .restore_state(desktop_window_state_flags())
            .map_err(|err| format!("failed to restore Knowlet window state: {err}"))?;
    }
    Ok(())
}

fn show_and_focus_window<R: tauri::Runtime>(
    window: &tauri::WebviewWindow<R>,
    description: &str,
) -> Result<(), String> {
    window
        .show()
        .map_err(|err| format!("failed to show {description}: {err}"))?;
    window
        .set_focus()
        .map_err(|err| format!("failed to focus {description}: {err}"))
}

fn should_hide_instead_of_close(label: &str) -> bool {
    label == WINDOW_MAIN
}

fn should_show_main_window_on_reopen(has_visible_windows: bool) -> bool {
    !has_visible_windows
}

fn build_initial_desktop_menu<R: tauri::Runtime>(
    handle: &tauri::AppHandle<R>,
) -> tauri::Result<Menu<R>> {
    build_desktop_menu(handle, &[], DIGEST_STATUS_IDLE)
}

fn build_desktop_menu<R: tauri::Runtime>(
    handle: &tauri::AppHandle<R>,
    recent_vaults: &[PathBuf],
    digest_status: &str,
) -> tauri::Result<Menu<R>> {
    let vault_menu = build_vault_menu(handle, recent_vaults)?;
    let digest_menu = build_digest_menu(handle, digest_status)?;
    let menu = Menu::default(handle)?;
    menu.insert(&vault_menu, 1)?;
    menu.insert(&digest_menu, 2)?;
    Ok(menu)
}

fn build_vault_menu<R: tauri::Runtime>(
    handle: &tauri::AppHandle<R>,
    recent_vaults: &[PathBuf],
) -> tauri::Result<Submenu<R>> {
    let manage_vaults = MenuItem::with_id(
        handle,
        MENU_MANAGE_VAULTS,
        "Manage Vaults...",
        true,
        None::<&str>,
    )?;
    let new_vault = MenuItem::with_id(
        handle,
        MENU_NEW_VAULT,
        "New Vault...",
        true,
        Some("CmdOrCtrl+Shift+N"),
    )?;
    let open_vault = MenuItem::with_id(
        handle,
        MENU_OPEN_VAULT,
        "Open Vault...",
        true,
        Some("CmdOrCtrl+O"),
    )?;
    let recent_vault = build_recent_vault_menu(handle, recent_vaults)?;
    Submenu::with_id_and_items(
        handle,
        "vault",
        "Vault",
        true,
        &[&manage_vaults, &new_vault, &open_vault, &recent_vault],
    )
}

fn build_recent_vault_menu<R: tauri::Runtime>(
    handle: &tauri::AppHandle<R>,
    vaults: &[PathBuf],
) -> tauri::Result<Submenu<R>> {
    let recent_menu = Submenu::with_id(handle, MENU_OPEN_RECENT_VAULT, "Open Recent", true)?;

    if vaults.is_empty() {
        let empty = MenuItem::with_id(
            handle,
            MENU_OPEN_RECENT_VAULT_EMPTY,
            "No Recent Vaults",
            false,
            None::<&str>,
        )?;
        recent_menu.append(&empty)?;
        return Ok(recent_menu);
    }

    for vault in vaults {
        // recent-vaults.json only ever holds UTF-8 paths.
        let Some(id) = open_recent_vault_menu_id(vault) else {
            continue;
        };
        let item = MenuItem::with_id(
            handle,
            id,
            recent_vault_menu_label(vault),
            true,
            None::<&str>,
        )?;
        recent_menu.append(&item)?;
    }
    Ok(recent_menu)
}

fn build_digest_menu<R: tauri::Runtime>(
    handle: &tauri::AppHandle<R>,
    status: &str,
) -> tauri::Result<Submenu<R>> {
    let digest_status = MenuItem::with_id(
        handle,
        MENU_DIGEST_STATUS,
        digest_status_menu_label(status),
        false,
        None::<&str>,
    )?;
    let open_digest =
        MenuItem::with_id(handle, MENU_OPEN_DIGEST, "Open Digest", true, None::<&str>)?;
    let pull_digest = MenuItem::with_id(
        handle,
        MENU_PULL_DIGEST,
        "Pull Digest Now",
        true,
        None::<&str>,
    )?;
    Submenu::with_id_and_items(
        handle,
        MENU_DIGEST,
        "Digest",
        true,
        &[&digest_status, &open_digest, &pull_digest],
    )
}

fn refresh_desktop_menu(app: &tauri::AppHandle) -> Result<(), String> {
    let vaults = recent_vaults_path(app)
        .map(|path| load_valid_recent_vaults(&path))
        .unwrap_or_default();
    let digest_status = app
        .state::<DesktopState>()
        .digest_status
        .lock()
        .unwrap_or_else(PoisonError::into_inner)
        .clone();
    let menu = build_desktop_menu(app, &vaults, &digest_status)
        .map_err(|err| format!("failed to rebuild desktop menu: {err}"))?;
    app.set_menu(menu)
        .map(|_| ())
        .map_err(|err| format!("failed to set desktop menu: {err}"))
}

fn recent_vaults_path<R: tauri::Runtime>(app: &tauri::AppHandle<R>) -> Result<PathBuf, String> {
    app.path()
        .app_config_dir()
        .map(|dir| dir.join(recent_vaults_filename()))
        .map_err(|err| format!("failed to resolve desktop config directory: {err}"))
}

fn backend_port_path<R: tauri::Runtime>(app: &tauri::AppHandle<R>) -> Result<PathBuf, String> {
    app.path()
        .app_config_dir()
        .map(|dir| {
            dir.join(scoped_desktop_state_filename(
                BACKEND_PORT_FILENAME,
                desktop_data_scope(),
            ))
        })
        .map_err(|err| format!("failed to resolve desktop config directory: {err}"))
}

/// Best effort, like the recent-vaults record: a failed write only costs the
/// next launch a stable origin.
fn remember_backend_port(
    path: &Path,
    preferred: Option<u16>,
    used: u16,
    held_by_previous_backend: Option<u16>,
) {
    if should_persist_port(preferred, used, held_by_previous_backend) {
        let _ = save_preferred_port(path, used);
    }
}

fn drive_account_vault_path<R: tauri::Runtime>(
    app: &tauri::AppHandle<R>,
) -> Result<PathBuf, String> {
    app.path()
        .app_config_dir()
        .map(|dir| dir.join(scoped_desktop_state_filename(
            DRIVE_ACCOUNT_VAULT_DIR,
            desktop_data_scope(),
        )))
        .map_err(|err| format!("failed to resolve desktop config directory: {err}"))
}

fn ensure_drive_account_vault<R: tauri::Runtime>(
    app: &tauri::AppHandle<R>,
) -> Result<PathBuf, String> {
    let vault = drive_account_vault_path(app)?;
    if !vault.join(".knowlet").is_dir() {
        initialize_vault_layout(&vault)?;
    }
    Ok(vault)
}

fn drive_account_status<R: tauri::Runtime>(
    app: &tauri::AppHandle<R>,
) -> Result<DriveAccountStatus, String> {
    let vault = drive_account_vault_path(app)?;
    let creds_path = vault.join(".knowlet").join("sync_credentials.json");
    if !creds_path.is_file() {
        return Ok(DriveAccountStatus {
            connected: false,
            user_email: None,
            user_display_name: None,
        });
    }
    let raw = std::fs::read_to_string(&creds_path)
        .map_err(|err| format!("failed to read Drive credentials status: {err}"))?;
    let creds: SyncCredentialsFile = serde_json::from_str(&raw)
        .map_err(|err| format!("failed to parse Drive credentials status: {err}"))?;
    Ok(DriveAccountStatus {
        connected: true,
        user_email: creds.user_email,
        user_display_name: creds.user_display_name,
    })
}

fn run_backend_cli(vault: &Path, args: &[String], lifetime: CliLifetime) -> Result<String, String> {
    let repo_root = repo_root_from_manifest()?;
    let current_exe = std::env::current_exe()
        .map_err(|err| format!("failed to resolve current executable: {err}"))?;
    let backend_program =
        resolve_backend_program(std::env::var_os(BACKEND_BIN_ENV), &current_exe, &repo_root)?;
    run_backend_command(&backend_program, vault, args, lifetime)
}

fn open_vault_from_menu(app: &tauri::AppHandle) -> Result<(), String> {
    let Some(path) = pick_vault_folder() else {
        return Ok(());
    };
    let vault = validate_vault_dir(&path)?;
    switch_to_vault(app, vault).map(|_| ())
}

fn open_recent_vault_from_menu(app: &tauri::AppHandle, vault: &Path) -> Result<(), String> {
    let vault = validate_vault_dir(vault)
        .map_err(|err| format!("recent vault is no longer available: {err}"))?;
    switch_to_vault(app, vault).map(|_| ())
}

fn switch_to_vault(app: &tauri::AppHandle, vault: PathBuf) -> Result<DesktopStatus, String> {
    let state = app.state::<DesktopState>();
    let _switching = state
        .vault_switch
        .lock()
        .map_err(|_| "desktop vault switch lock poisoned".to_string())?;
    let (current_vault, current_port) = state
        .backend
        .lock()
        .map_err(|_| "desktop backend state lock poisoned".to_string())?
        .as_ref()
        .map(|backend| (backend.vault.clone(), backend.port))
        .unzip();
    if current_vault.as_ref() == Some(&vault) {
        record_vault_as_recent(app, &vault);
        refresh_desktop_menu(app)?;
        close_vault_launcher(app);
        show_main_window(app)?;
        let state = app.state::<DesktopState>();
        let backend = state
            .backend
            .lock()
            .map_err(|_| "desktop backend state lock poisoned".to_string())?;
        let backend = backend
            .as_ref()
            .ok_or_else(|| "knowlet backend is not running".to_string())?;
        return Ok(DesktopStatus {
            backend_url: backend.url.clone(),
            vault: backend.vault.display().to_string(),
        });
    }

    let current_exe = std::env::current_exe()
        .map_err(|err| format!("failed to resolve current executable: {err}"))?;
    let dev_frontend_dist = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../dist");
    let frontend_dist = resolve_frontend_dist(&current_exe, &dev_frontend_dist)?;
    let port_path = backend_port_path(app).ok();
    let preferred_port = port_path.as_deref().and_then(load_preferred_port);
    let recent_vaults = recent_vaults_path(app).ok();
    announce_vault_switch(app, &vault, current_vault.is_some());

    // Taken out of the state (and stopped by swap_backend) outside the state
    // lock: a graceful shutdown takes seconds and desktop_status must stay
    // responsive. The switch lock still keeps a second switch out.
    let previous = state
        .backend
        .lock()
        .map_err(|_| "desktop backend state lock poisoned".to_string())?
        .take();
    let swap = swap_backend(
        previous.map(|backend| {
            let vault = backend.vault.clone();
            (backend, vault)
        }),
        &vault,
        |mut previous| previous.stop(),
        |vault| {
            BackendProcess::start(
                vault.to_path_buf(),
                frontend_dist.clone(),
                preferred_port,
                recent_vaults.as_deref(),
            )
        },
    );

    match swap {
        BackendSwap::Switched(backend) => {
            let url = backend.url.clone();
            if let Some(path) = &port_path {
                remember_backend_port(path, preferred_port, backend.port, current_port);
            }
            set_running_backend(&state, backend)?;
            if let Err(err) = open_main_window(app, &url) {
                emit_vault_switch_end(app);
                return Err(err);
            }
            record_vault_as_recent(app, &vault);
            let menu_result = refresh_desktop_menu(app);
            close_vault_launcher(app);
            menu_result?;
            Ok(DesktopStatus {
                backend_url: url,
                vault: vault.display().to_string(),
            })
        }
        BackendSwap::Restored { previous, error } => {
            let url = previous.url.clone();
            set_running_backend(&state, previous)?;
            // The page lost its backend while it was stopped; reload it.
            let _ = open_main_window(app, &url);
            emit_vault_switch_end(app);
            Err(error)
        }
        BackendSwap::Failed { error } => {
            if current_vault.is_some() {
                if let Some(window) = app.get_webview_window(WINDOW_MAIN) {
                    let _ = window.close();
                }
                let _ = show_vault_launcher(app);
            }
            let _ = refresh_desktop_menu(app);
            Err(error)
        }
    }
}

/// How a vault switch replaced the running backend.
enum BackendSwap<B> {
    /// The requested vault's backend is running.
    Switched(B),
    /// The requested vault failed to start; the previous vault runs again.
    Restored { previous: B, error: String },
    /// Nothing is running: the requested vault failed, and so did the
    /// previous one (or there was none).
    Failed { error: String },
}

/// Stops the running backend before starting the requested vault's, so the
/// new one can bind the same port. The port is part of the main window's
/// origin, and theme, open tabs, Discuss history and unsaved-text recovery
/// live in that origin's localStorage; starting the new backend first forced
/// it onto a temporary port for the rest of the session. If the requested
/// vault fails to start, the previous vault is started again (on the same
/// port, now free) so a failed switch leaves the user where they were.
fn swap_backend<B>(
    running: Option<(B, PathBuf)>,
    requested: &Path,
    stop: impl FnOnce(B),
    mut start: impl FnMut(&Path) -> Result<B, String>,
) -> BackendSwap<B> {
    let previous_vault = running.map(|(backend, vault)| {
        stop(backend);
        vault
    });
    let error = match start(requested) {
        Ok(backend) => return BackendSwap::Switched(backend),
        Err(error) => error,
    };
    match previous_vault.map(|vault| start(&vault)) {
        Some(Ok(previous)) => BackendSwap::Restored { previous, error },
        Some(Err(restore_error)) => BackendSwap::Failed {
            error: format!("{error}\n\nThe previous vault could not be reopened either: {restore_error}"),
        },
        None => BackendSwap::Failed { error },
    }
}

fn set_running_backend(state: &DesktopState, backend: BackendProcess) -> Result<(), String> {
    *state
        .backend
        .lock()
        .map_err(|_| "desktop backend state lock poisoned".to_string())? = Some(backend);
    Ok(())
}

/// Shows the switching overlay in the main window and, when that window has
/// a vault open, waits (bounded) for it to report that its pending saves
/// have landed: the backend they go to is stopped next.
fn announce_vault_switch(app: &tauri::AppHandle, vault: &Path, has_open_vault: bool) {
    let window_open = app.get_webview_window(WINDOW_MAIN).is_some();
    if !(has_open_vault && window_open) {
        emit_vault_switch_start(app, vault);
        return;
    }
    let state = app.state::<DesktopState>();
    let (settled, wait) = sync_channel(1);
    *state
        .switch_settled
        .lock()
        .unwrap_or_else(PoisonError::into_inner) = Some(settled);
    emit_vault_switch_start(app, vault);
    let _ = wait.recv_timeout(VAULT_SWITCH_SETTLE_TIMEOUT);
    state
        .switch_settled
        .lock()
        .unwrap_or_else(PoisonError::into_inner)
        .take();
}

fn resolve_startup_vault(
    env_vault: Option<OsString>,
    recent_vaults_path: &Path,
) -> Result<Option<PathBuf>, String> {
    if let Some(path) = env_vault {
        let vault = validate_vault_dir(&PathBuf::from(path))?;
        let _ = record_recent_vault(recent_vaults_path, &vault);
        return Ok(Some(vault));
    }

    Ok(load_valid_recent_vaults(recent_vaults_path)
        .first()
        .cloned())
}

fn show_vault_launcher<R: tauri::Runtime>(app: &tauri::AppHandle<R>) -> Result<(), String> {
    if let Some(window) = app.get_webview_window(WINDOW_VAULT_LAUNCHER) {
        window
            .show()
            .map_err(|err| format!("failed to show vault launcher: {err}"))?;
        return window
            .set_focus()
            .map_err(|err| format!("failed to focus vault launcher: {err}"));
    }

    build_desktop_window(
        WebviewWindowBuilder::new(
            app,
            WINDOW_VAULT_LAUNCHER,
            WebviewUrl::App(VAULT_LAUNCHER_URL.into()),
        )
        .title("Knowlet Vaults")
        .inner_size(920.0, 640.0)
        .min_inner_size(760.0, 560.0),
        "vault launcher",
    )
}

/// The page URL for a backend at `backend_url`. The backend keeps its port
/// across launches, and versions up to 0.0.29 let WebKit cache index.html
/// for hours; a per-version URL never hits such an entry, so an update
/// always shows its own UI.
fn main_window_url(backend_url: &str) -> String {
    format!(
        "{}/?v={}",
        backend_url.trim_end_matches('/'),
        env!("CARGO_PKG_VERSION")
    )
}

fn open_main_window(app: &tauri::AppHandle, backend_url: &str) -> Result<(), String> {
    let url = main_window_url(backend_url);
    if let Some(window) = app.get_webview_window(WINDOW_MAIN) {
        window
            .navigate(url.parse().map_err(|err| format!("{err}"))?)
            .map_err(|err| format!("failed to navigate Knowlet window: {err}"))?;
        window
            .show()
            .map_err(|err| format!("failed to show Knowlet window: {err}"))?;
        return window
            .set_focus()
            .map_err(|err| format!("failed to focus Knowlet window: {err}"));
    }

    build_desktop_window(
        WebviewWindowBuilder::new(
            app,
            WINDOW_MAIN,
            WebviewUrl::External(url.parse().map_err(|err| format!("{err}"))?),
        )
        .title("Knowlet")
        .inner_size(1280.0, 860.0)
        .min_inner_size(980.0, 640.0),
        "Knowlet window",
    )
}

/// Builds a window hidden, restores its saved geometry, and shows it once its
/// first page load finishes (VS Code / Electron's `ready-to-show` pattern).
///
/// On macOS, tao applies the restored size, position and maximize
/// asynchronously on the main queue, while `show()` is synchronous. Showing
/// right after `restore_state` therefore put the window on screen at its
/// default size and then animated it to the saved frame. By the time the
/// first page load finishes those queued changes have run, so the window
/// appears at its final frame with its content already painted.
fn build_desktop_window<R: tauri::Runtime>(
    builder: WebviewWindowBuilder<'_, R, tauri::AppHandle<R>>,
    description: &'static str,
) -> Result<(), String> {
    let reveal = Arc::new(WindowReveal::default());
    let reveal_on_load = Arc::clone(&reveal);
    let window = builder
        .resizable(true)
        .visible(false)
        .on_page_load(move |window, payload| {
            // Page-load callbacks run on the main thread.
            if should_reveal_on_page_load(payload.event()) && reveal_on_load.claim() {
                reveal_new_window(&window, description);
            }
        })
        .build()
        .map_err(|err| format!("failed to open {description}: {err}"))?;
    // The page-load handler is already attached, so failing here would leave
    // a window that still appears while the caller reports a failed launch.
    // A geometry restore is cosmetic: fall back to the default frame.
    let _ = restore_desktop_window_state(&window);

    std::thread::spawn(move || {
        std::thread::sleep(WINDOW_REVEAL_FALLBACK);
        if reveal.claim() {
            let target = window.clone();
            let _ = window.run_on_main_thread(move || reveal_new_window(&target, description));
        }
    });
    Ok(())
}

/// Shows a new window for the first time. Must run on the main thread.
fn reveal_new_window<R: tauri::Runtime>(window: &tauri::WebviewWindow<R>, description: &str) {
    // The window is already at its final frame, but macOS still scales a newly
    // ordered-in window up from ~98%, which reads as the window resizing at
    // launch. Windows Safari or Activity Monitor restore at launch appear
    // without it; later hides and shows keep the system animation.
    #[cfg(target_os = "macos")]
    macos_window::set_animation_behavior(window, macos_window::ANIMATION_BEHAVIOR_NONE);
    let _ = show_and_focus_window(window, description);
    #[cfg(target_os = "macos")]
    macos_window::set_animation_behavior(window, macos_window::ANIMATION_BEHAVIOR_DEFAULT);
}

#[cfg(target_os = "macos")]
mod macos_window {
    use objc2::msg_send;
    use objc2::runtime::AnyObject;

    // NSWindowAnimationBehavior values from AppKit's NSWindow.h.
    pub const ANIMATION_BEHAVIOR_DEFAULT: isize = 0;
    pub const ANIMATION_BEHAVIOR_NONE: isize = 2;

    /// Must be called on the main thread.
    pub fn set_animation_behavior<R: tauri::Runtime>(
        window: &tauri::WebviewWindow<R>,
        behavior: isize,
    ) {
        let Ok(ns_window) = window.ns_window() else {
            return;
        };
        // SAFETY: tao owns a live NSWindow for every open Tauri window, and
        // the caller runs on the main thread as AppKit requires.
        unsafe {
            let Some(ns_window) = (ns_window as *const AnyObject).as_ref() else {
                return;
            };
            let _: () = msg_send![ns_window, setAnimationBehavior: behavior];
        }
    }
}

fn should_reveal_on_page_load(event: PageLoadEvent) -> bool {
    matches!(event, PageLoadEvent::Finished)
}

/// Lets exactly one of the page-load handler and the fallback timer show a new
/// window. Later page loads (reloads, vault switches) must not re-show a
/// window the user has hidden.
#[derive(Default)]
struct WindowReveal(AtomicBool);

impl WindowReveal {
    fn claim(&self) -> bool {
        !self.0.swap(true, Ordering::SeqCst)
    }
}

fn close_vault_launcher(app: &tauri::AppHandle) {
    if let Some(window) = app.get_webview_window(WINDOW_VAULT_LAUNCHER) {
        let _ = window.close();
    }
}

fn record_vault_as_recent(app: &tauri::AppHandle, vault: &std::path::Path) {
    if let Ok(recent_vaults_path) = recent_vaults_path(app) {
        let _ = record_recent_vault(&recent_vaults_path, vault);
    }
}

fn recent_vault_summary(path: &Path) -> RecentVaultSummary {
    RecentVaultSummary {
        name: path
            .file_name()
            .and_then(|value| value.to_str())
            .unwrap_or("Vault")
            .to_string(),
        parent: path
            .parent()
            .and_then(|value| value.to_str())
            .unwrap_or("")
            .to_string(),
        path: path.display().to_string(),
    }
}

fn vault_switch_event(path: &Path) -> VaultSwitchEvent {
    VaultSwitchEvent {
        vault_name: path
            .file_name()
            .and_then(|value| value.to_str())
            .unwrap_or("Vault")
            .to_string(),
        vault: path.display().to_string(),
    }
}

fn emit_vault_switch_start(app: &tauri::AppHandle, vault: &Path) {
    let _ = app.emit_to(
        WINDOW_MAIN,
        EVENT_VAULT_SWITCH_START,
        vault_switch_event(vault),
    );
}

fn emit_vault_switch_end(app: &tauri::AppHandle) {
    let _ = app.emit_to(WINDOW_MAIN, EVENT_VAULT_SWITCH_END, ());
}

fn open_recent_vault_menu_id(vault: &Path) -> Option<String> {
    Some(format!(
        "{MENU_OPEN_RECENT_VAULT_PREFIX}{}",
        vault.to_str()?
    ))
}

fn parse_open_recent_vault_menu_id(id: &str) -> Option<PathBuf> {
    let vault = Path::new(id.strip_prefix(MENU_OPEN_RECENT_VAULT_PREFIX)?);
    vault.is_absolute().then(|| vault.to_path_buf())
}

fn recent_vault_menu_label(path: &std::path::Path) -> String {
    let name = path
        .file_name()
        .and_then(|value| value.to_str())
        .unwrap_or_else(|| path.to_str().unwrap_or("Vault"));
    match path.parent().and_then(|parent| parent.to_str()) {
        Some(parent) if !parent.is_empty() => format!("{name} ({parent})"),
        _ => name.to_string(),
    }
}

fn emit_to_main_window(app: &tauri::AppHandle, event: &str) {
    let _ = app.emit_to(WINDOW_MAIN, event, ());
}

fn update_digest_menu_status(app: &tauri::AppHandle, status: &str) -> Result<(), String> {
    // Menu::get only searches top-level entries; the status item sits inside
    // the Digest submenu.
    let item = app
        .menu()
        .and_then(|menu| menu.get(MENU_DIGEST))
        .and_then(|digest| digest.as_submenu()?.get(MENU_DIGEST_STATUS))
        .ok_or_else(|| "Digest menu status item is missing".to_string())?;
    let Some(item) = item.as_menuitem() else {
        return Err("Digest menu status entry is not a menu item".to_string());
    };
    item.set_text(digest_status_menu_label(status))
        .map_err(|err| format!("failed to update Digest menu status: {err}"))?;
    item.set_enabled(false)
        .map_err(|err| format!("failed to disable Digest menu status: {err}"))
}

fn digest_status_menu_label(status: &str) -> &'static str {
    match status {
        "running" => "Status: Pulling...",
        "ok" => "Status: Updated",
        "error" => "Status: Needs Attention",
        "paused" => "Status: Paused",
        _ => "Status: Idle",
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn desktop_external_links_register_opener_plugin() {
        let source = include_str!("lib.rs");
        // Split the expected source token so this assertion cannot satisfy
        // itself before the production builder registers the plugin.
        let opener_init = ["tauri_plugin_", "opener::init()"].concat();

        assert!(source.contains(&opener_init));
    }

    #[test]
    fn desktop_external_links_limit_opener_capability_to_http_and_https() {
        let capability: serde_json::Value =
            serde_json::from_str(include_str!("../capabilities/default.json"))
                .expect("default desktop capability should be valid JSON");
        let permissions = capability
            .get("permissions")
            .and_then(serde_json::Value::as_array)
            .expect("default desktop capability should declare permissions");
        let opener_permissions = permissions
            .iter()
            .filter(|permission| {
                permission
                    .as_str()
                    .map(|identifier| identifier.starts_with("opener:"))
                    .or_else(|| {
                        permission
                            .get("identifier")
                            .and_then(serde_json::Value::as_str)
                            .map(|identifier| identifier.starts_with("opener:"))
                    })
                    .unwrap_or(false)
            })
            .collect::<Vec<_>>();

        assert_eq!(
            opener_permissions.len(),
            1,
            "desktop should grant one narrowly-scoped opener permission"
        );
        let opener = opener_permissions[0];
        assert_eq!(
            opener.get("identifier").and_then(serde_json::Value::as_str),
            Some("opener:allow-open-url")
        );
        assert!(
            opener.get("deny").is_none(),
            "the allow-list should not be weakened by a separate deny shape"
        );

        let mut allowed_urls = opener
            .get("allow")
            .and_then(serde_json::Value::as_array)
            .expect("opener URL permission should declare an allow-list")
            .iter()
            .map(|scope| {
                scope
                    .get("url")
                    .and_then(serde_json::Value::as_str)
                    .expect("each opener scope should contain a URL pattern")
            })
            .collect::<Vec<_>>();
        allowed_urls.sort_unstable();

        assert_eq!(allowed_urls, vec!["http://*", "https://*"]);
    }

    #[test]
    fn desktop_capability_allows_updater_from_loopback_backend() {
        let capability: serde_json::Value =
            serde_json::from_str(include_str!("../capabilities/default.json"))
                .expect("default desktop capability should be valid JSON");
        let permissions = capability
            .get("permissions")
            .and_then(serde_json::Value::as_array)
            .expect("default desktop capability should declare permissions");
        let has_permission = |permission: &str| {
            permissions
                .iter()
                .any(|value| value.as_str() == Some(permission))
        };

        assert!(has_permission("updater:default"));
        assert!(has_permission("process:allow-restart"));

        let remote_urls = capability
            .pointer("/remote/urls")
            .and_then(serde_json::Value::as_array)
            .expect("desktop backend is served from a loopback HTTP URL");
        let has_remote_url =
            |url: &str| remote_urls.iter().any(|value| value.as_str() == Some(url));

        assert!(has_remote_url("http://127.0.0.1:*"));
        assert!(has_remote_url("http://localhost:*"));

        let windows = capability
            .get("windows")
            .and_then(serde_json::Value::as_array)
            .expect("desktop capability should list allowed windows");
        let has_window = |label: &str| windows.iter().any(|value| value.as_str() == Some(label));
        assert!(has_window(super::WINDOW_MAIN));
        assert!(has_window(super::WINDOW_VAULT_LAUNCHER));
    }

    #[test]
    fn vault_launcher_can_install_updates_and_restart() {
        // When a release's backend cannot start, the launcher is the only
        // window left, so it must be able to install the fix. Its page is a
        // local app page, which a capability covers unless it sets
        // `local: false`.
        for permission in ["updater:default", "process:allow-restart"] {
            assert!(
                permission_allowed(permission, super::WINDOW_VAULT_LAUNCHER, None),
                "vault launcher is not granted {permission}"
            );
        }
    }

    fn desktop_capabilities() -> Vec<serde_json::Value> {
        let dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("capabilities");
        let mut capabilities = std::fs::read_dir(&dir)
            .unwrap()
            .map(|entry| entry.unwrap().path())
            .filter(|path| path.extension().is_some_and(|ext| ext == "json"))
            .map(|path| {
                serde_json::from_str(&std::fs::read_to_string(&path).unwrap())
                    .unwrap_or_else(|err| panic!("{} is not valid JSON: {err}", path.display()))
            })
            .collect::<Vec<serde_json::Value>>();
        capabilities.sort_by_key(|capability| capability["identifier"].to_string());
        capabilities
    }

    fn json_strings(value: &serde_json::Value) -> Vec<&str> {
        value
            .as_array()
            .map(|items| items.iter().filter_map(serde_json::Value::as_str).collect())
            .unwrap_or_default()
    }

    /// `desktop_*` command names a frontend source file passes to invoke().
    fn invoked_desktop_commands(source: &str) -> Vec<String> {
        let mut commands = source
            .split("\"desktop_")
            .skip(1)
            .filter_map(|rest| rest.split_once('"'))
            .filter(|(name, _)| name.chars().all(|c| c.is_ascii_lowercase() || c == '_'))
            .map(|(name, _)| format!("desktop_{name}"))
            .collect::<Vec<_>>();
        commands.sort();
        commands.dedup();
        commands
    }

    /// Whether some capability grants `permission` to `window` for pages from
    /// `origin` (`None` = the app's own local pages, `Some(url)` = a remote
    /// pattern).
    fn permission_allowed(permission: &str, window: &str, origin: Option<&str>) -> bool {
        desktop_capabilities().iter().any(|capability| {
            let origin_allowed = match origin {
                None => capability["local"].as_bool().unwrap_or(true),
                Some(url) => json_strings(&capability["remote"]["urls"]).contains(&url),
            };
            origin_allowed
                && json_strings(&capability["windows"]).contains(&window)
                && json_strings(&capability["permissions"]).contains(&permission)
        })
    }

    /// Whether some capability lets `window` call app command `command`.
    fn command_allowed(command: &str, window: &str, origin: Option<&str>) -> bool {
        let permission = format!("allow-{}", command.replace('_', "-"));
        permission_allowed(&permission, window, origin)
    }

    #[test]
    fn desktop_capabilities_grant_every_command_the_frontend_invokes() {
        // Tauri rejects app commands from the backend-served (remote) page
        // unless a capability grants them, and once the app declares a
        // manifest it checks the launcher's local page too. A rejected
        // invoke is swallowed by the callers, so nothing else would notice.
        let main_window =
            invoked_desktop_commands(include_str!("../../src/components/AppShell/AppShell.tsx"));
        let launcher = invoked_desktop_commands(include_str!(
            "../../src/components/DesktopVaultLauncher.tsx"
        ));
        assert!(main_window.contains(&"desktop_set_digest_status".to_string()));
        assert!(launcher.contains(&"desktop_open_vault".to_string()));

        for command in &main_window {
            for origin in ["http://127.0.0.1:*", "http://localhost:*"] {
                assert!(
                    command_allowed(command, super::WINDOW_MAIN, Some(origin)),
                    "main window ({origin}) cannot call {command}"
                );
            }
        }
        for command in &launcher {
            assert!(
                command_allowed(command, super::WINDOW_VAULT_LAUNCHER, None),
                "vault launcher cannot call {command}"
            );
        }
    }

    /// A stand-in backend: records what happened to it in a shared log.
    struct FakeBackend(&'static str);

    fn run_swap(
        running: Option<&'static str>,
        requested: &'static str,
        healthy: &[&'static str],
    ) -> (super::BackendSwap<FakeBackend>, Vec<String>) {
        let log = std::cell::RefCell::new(Vec::new());
        let swap = super::swap_backend(
            running.map(|vault| (FakeBackend(vault), std::path::PathBuf::from(vault))),
            std::path::Path::new(requested),
            |backend| log.borrow_mut().push(format!("stop {}", backend.0)),
            |vault| {
                let vault = vault.to_str().unwrap();
                log.borrow_mut().push(format!("start {vault}"));
                let name = *healthy
                    .iter()
                    .find(|name| **name == vault)
                    .ok_or_else(|| format!("{vault} failed"))?;
                Ok(FakeBackend(name))
            },
        );
        (swap, log.into_inner())
    }

    #[test]
    fn vault_switch_stops_the_running_backend_before_starting_the_next() {
        // Starting first made the next backend miss the preferred port (the
        // page origin, so localStorage) for the rest of the session.
        let (swap, log) = run_swap(Some("/a"), "/b", &["/a", "/b"]);
        assert_eq!(log, ["stop /a", "start /b"]);
        assert!(matches!(swap, super::BackendSwap::Switched(FakeBackend("/b"))));
    }

    #[test]
    fn failed_vault_switch_reopens_the_previous_vault() {
        let (swap, log) = run_swap(Some("/a"), "/b", &["/a"]);
        assert_eq!(log, ["stop /a", "start /b", "start /a"]);
        match swap {
            super::BackendSwap::Restored { previous, error } => {
                assert_eq!(previous.0, "/a");
                assert_eq!(error, "/b failed");
            }
            _ => panic!("expected the previous vault to be restored"),
        }
    }

    #[test]
    fn failed_vault_switch_reports_both_errors_when_nothing_restarts() {
        let (swap, log) = run_swap(Some("/a"), "/b", &[]);
        assert_eq!(log, ["stop /a", "start /b", "start /a"]);
        match swap {
            super::BackendSwap::Failed { error } => {
                assert!(error.starts_with("/b failed"), "{error}");
                assert!(error.contains("/a failed"), "{error}");
            }
            _ => panic!("expected the switch to fail"),
        }
    }

    #[test]
    fn first_vault_open_has_nothing_to_stop_or_restore() {
        let (swap, log) = run_swap(None, "/b", &[]);
        assert_eq!(log, ["start /b"]);
        assert!(matches!(swap, super::BackendSwap::Failed { error } if error == "/b failed"));
    }

    #[test]
    fn main_window_may_report_that_a_vault_switch_can_proceed() {
        assert!(command_allowed(
            "desktop_vault_switch_ready",
            "main",
            Some("http://127.0.0.1:*")
        ));
    }

    #[test]
    fn backend_served_pages_cannot_manage_vaults() {
        // The main window shows whatever the loopback backend serves; only
        // the bundled launcher page may switch, create, restore or delete.
        for capability in desktop_capabilities() {
            if json_strings(&capability["remote"]["urls"]).is_empty() {
                continue;
            }
            let permissions = json_strings(&capability["permissions"]);
            for command in [
                "desktop_open_vault",
                "desktop_create_vault",
                "desktop_delete_vault",
                "desktop_restore_remote_vault",
                "desktop_drive_connect",
            ] {
                let permission = format!("allow-{}", command.replace('_', "-"));
                assert!(
                    !permissions.contains(&permission.as_str()),
                    "{} grants {permission} to remote pages",
                    capability["identifier"]
                );
            }
        }
    }

    #[test]
    fn app_manifest_declares_every_registered_command() {
        // Permissions only exist for commands listed in build.rs, and a
        // capability naming a missing permission fails the build.
        let source = include_str!("lib.rs");
        let handler = source
            .split("generate_handler![")
            .nth(1)
            .and_then(|rest| rest.split(']').next())
            .expect("lib.rs registers its commands with generate_handler!");
        let build_script = include_str!("../build.rs");
        for command in handler.split(',').map(str::trim).filter(|c| !c.is_empty()) {
            assert!(
                build_script.contains(&format!("\"{command}\"")),
                "build.rs app manifest is missing {command}"
            );
        }
    }

    #[test]
    fn digest_status_is_updated_inside_the_digest_submenu() {
        // Menu::get only searches top-level entries; the status item lives
        // in the Digest submenu, so a top-level lookup silently found nothing.
        let source = include_str!("lib.rs")
            .split("#[cfg(test)]")
            .next()
            .expect("lib.rs has non-test code");
        let update = source
            .split("fn update_digest_menu_status")
            .nth(1)
            .and_then(|rest| rest.split("\nfn ").next())
            .expect("lib.rs updates the Digest status item");

        assert!(update.contains(".get(MENU_DIGEST)"), "{update}");
        assert!(update.contains(".get(MENU_DIGEST_STATUS)"), "{update}");
    }

    #[test]
    fn desktop_capability_allows_window_state_plugin() {
        let capability: serde_json::Value =
            serde_json::from_str(include_str!("../capabilities/default.json"))
                .expect("default desktop capability should be valid JSON");
        let permissions = capability
            .get("permissions")
            .and_then(serde_json::Value::as_array)
            .expect("default desktop capability should declare permissions");

        assert!(permissions
            .iter()
            .any(|value| value.as_str() == Some("window-state:default")));
    }

    #[test]
    fn desktop_window_state_restores_geometry_but_not_visibility() {
        use tauri_plugin_window_state::StateFlags;

        let flags = super::desktop_window_state_flags();

        assert!(flags.contains(StateFlags::SIZE));
        assert!(flags.contains(StateFlags::POSITION));
        assert!(flags.contains(StateFlags::MAXIMIZED));
        assert!(flags.contains(StateFlags::FULLSCREEN));
        assert!(!flags.contains(StateFlags::VISIBLE));
    }

    #[test]
    fn desktop_registers_window_state_plugin() {
        let source = include_str!("lib.rs");

        assert!(source.contains("tauri_plugin_window_state::Builder::new()"));
        assert!(source.contains(".with_state_flags(desktop_window_state_flags())"));
        assert!(source.contains(".with_filename(desktop_window_state_filename())"));
    }

    #[test]
    fn desktop_windows_restore_their_state_exactly_once() {
        // The plugin restores every new window in on_window_ready, and the
        // window builders restore again before the first show. Two restores of
        // a maximized window queue two macOS zooms, which toggle: the window
        // visibly grew, shrank and grew again at launch.
        let source = include_str!("lib.rs")
            .split("#[cfg(test)]")
            .next()
            .expect("lib.rs has non-test code");

        assert!(source.contains(".skip_initial_state(WINDOW_MAIN)"));
        assert!(source.contains(".skip_initial_state(WINDOW_VAULT_LAUNCHER)"));
    }

    #[test]
    fn main_window_url_changes_with_the_app_version() {
        // The backend keeps its port across launches, so after an update the
        // window would reopen the URL WebKit cached the previous version's
        // index.html under and show the old UI. Versioning the URL makes
        // that cache entry unreachable.
        use std::str::FromStr;
        use tauri::utils::acl::RemoteUrlPattern;

        let url = super::main_window_url("http://127.0.0.1:50970");
        assert_eq!(
            url,
            format!("http://127.0.0.1:50970/?v={}", env!("CARGO_PKG_VERSION"))
        );
        assert_eq!(super::main_window_url("http://127.0.0.1:50970/"), url);

        // The page must keep its IPC access under the versioned URL.
        let parsed: tauri::Url = url.parse().unwrap();
        let capabilities = desktop_capabilities();
        let loopback: Vec<&str> = capabilities
            .iter()
            .flat_map(|capability| json_strings(&capability["remote"]["urls"]))
            .filter(|pattern| pattern.contains("127.0.0.1"))
            .collect();
        assert!(!loopback.is_empty());
        for pattern in loopback {
            let compiled = RemoteUrlPattern::from_str(pattern).unwrap();
            assert!(compiled.test(&parsed), "{pattern} rejects {url}");
        }
    }

    #[test]
    fn desktop_windows_reveal_only_after_first_page_load() {
        use tauri::webview::PageLoadEvent;

        assert!(!super::should_reveal_on_page_load(PageLoadEvent::Started));
        assert!(super::should_reveal_on_page_load(PageLoadEvent::Finished));
    }

    #[test]
    fn desktop_window_reveal_happens_once() {
        // Page load and the fallback timer race to show a new window; only the
        // first may show it, so a later reload of a window the user hid (Cmd+W)
        // does not pop it back up.
        let reveal = super::WindowReveal::default();

        assert!(reveal.claim());
        assert!(!reveal.claim());
        assert!(!reveal.claim());
    }

    #[test]
    fn desktop_initial_menu_uses_path_free_builder() {
        let source = include_str!("lib.rs");
        let initial_builder_call = [".menu(", "build_initial_desktop_menu)"].concat();
        let legacy_builder_call = [".menu(", "build_desktop_menu)"].concat();

        assert!(source.contains(&initial_builder_call));
        assert!(!source.contains(&legacy_builder_call));
    }

    #[test]
    fn vault_menu_exposes_manage_vaults_entry() {
        let source = include_str!("lib.rs");

        assert!(source.contains("MENU_MANAGE_VAULTS"));
        assert!(source.contains("\"Manage Vaults...\""));
        assert!(source.contains("event.id() == MENU_MANAGE_VAULTS"));
    }

    #[test]
    fn desktop_app_data_filenames_are_channel_scoped() {
        assert_eq!(
            super::scoped_desktop_state_filename(
                "recent-vaults.json",
                super::DesktopDataScope::Production
            ),
            "recent-vaults.json"
        );
        assert_eq!(
            super::scoped_desktop_state_filename(
                "recent-vaults.json",
                super::DesktopDataScope::Test
            ),
            "recent-vaults.test.json"
        );
        assert_eq!(
            super::desktop_window_state_filename_for_scope(super::DesktopDataScope::Production),
            ".window-state.json"
        );
        assert_eq!(
            super::desktop_window_state_filename_for_scope(super::DesktopDataScope::Test),
            ".window-state.test.json"
        );
    }

    #[test]
    fn digest_status_menu_label_maps_known_states() {
        assert_eq!(
            super::digest_status_menu_label("running"),
            "Status: Pulling..."
        );
        assert_eq!(super::digest_status_menu_label("ok"), "Status: Updated");
        assert_eq!(
            super::digest_status_menu_label("error"),
            "Status: Needs Attention"
        );
        assert_eq!(super::digest_status_menu_label("paused"), "Status: Paused");
        assert_eq!(super::digest_status_menu_label("idle"), "Status: Idle");
        assert_eq!(super::digest_status_menu_label("unknown"), "Status: Idle");
    }

    #[test]
    fn open_recent_vault_menu_item_opens_the_vault_it_shows() {
        // The click must not be resolved against a reloaded list: an entry
        // that reappears or disappears meanwhile would shift every index.
        let vault = std::path::Path::new("/Volumes/SSD/Research Notes-2");
        let id = super::open_recent_vault_menu_id(vault).unwrap();

        assert_eq!(
            super::parse_open_recent_vault_menu_id(&id),
            Some(vault.to_path_buf())
        );
        assert_eq!(
            super::parse_open_recent_vault_menu_id(super::MENU_OPEN_RECENT_VAULT_EMPTY),
            None
        );
        assert_eq!(
            super::parse_open_recent_vault_menu_id(super::MENU_OPEN_RECENT_VAULT),
            None
        );
        assert_eq!(super::parse_open_recent_vault_menu_id("open-vault"), None);
    }

    #[test]
    fn recent_vault_menu_label_includes_leaf_and_parent() {
        let path = std::path::Path::new("/tmp/knowlet-vaults/research");

        assert_eq!(
            super::recent_vault_menu_label(path),
            "research (/tmp/knowlet-vaults)"
        );
    }

    #[test]
    fn startup_falls_back_to_launcher_when_last_vault_cannot_start() {
        let plan =
            super::plan_startup_window(Some(std::path::PathBuf::from("/tmp/broken-vault")), |_| {
                Err::<(), String>("backend exited before health check passed".to_string())
            });

        match plan {
            super::StartupWindow::Launcher { error } => assert_eq!(
                error.as_deref(),
                Some("backend exited before health check passed")
            ),
            super::StartupWindow::Main(()) => {
                panic!("a failed backend must not open the main window")
            }
        }
    }

    #[test]
    fn startup_opens_main_window_when_vault_starts() {
        let plan =
            super::plan_startup_window(Some(std::path::PathBuf::from("/tmp/vault")), |vault| {
                Ok::<_, String>(vault)
            });

        assert!(matches!(
            plan,
            super::StartupWindow::Main(path) if path == std::path::Path::new("/tmp/vault")
        ));
    }

    #[test]
    fn startup_without_recent_vault_shows_launcher_without_error() {
        let plan = super::plan_startup_window(None, |_| -> Result<(), String> {
            panic!("no vault means no backend start")
        });

        assert!(matches!(
            plan,
            super::StartupWindow::Launcher { error: None }
        ));
    }

    #[test]
    fn blocking_vault_commands_run_off_the_main_thread() {
        // Synchronous Tauri commands execute on the main thread; these spawn
        // backends, wait for health checks, or wait on Drive/OAuth.
        let source = include_str!("lib.rs");
        for command in [
            "desktop_pick_existing_vault",
            "desktop_create_vault",
            "desktop_open_vault",
            "desktop_delete_vault",
            "desktop_drive_connect",
            "desktop_remote_vaults",
            "desktop_restore_remote_vault",
        ] {
            assert!(
                source.contains(&format!("async fn {command}(")),
                "{command} must be an async command"
            );
        }
    }

    #[test]
    fn dock_close_policy_only_intercepts_main_window() {
        assert!(super::should_hide_instead_of_close("main"));
        assert!(!super::should_hide_instead_of_close("settings"));
    }

    #[test]
    fn dock_reopen_policy_only_shows_window_when_none_are_visible() {
        assert!(super::should_show_main_window_on_reopen(false));
        assert!(!super::should_show_main_window_on_reopen(true));
    }
}
