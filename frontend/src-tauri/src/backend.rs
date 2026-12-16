use std::ffi::OsString;
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

use serde::Serialize;

const LOOPBACK_HOST: &str = "127.0.0.1";
pub(crate) const VAULT_MARKER_DIR: &str = ".knowlet";
/// Files `knowlet vault init` writes into the marker dir (config.toml since
/// the first release, vault.json since vault identities).
const VAULT_STATE_FILES: &[&str] = &["config.toml", "vault.json"];
const KNOWLET_HOME_ENV: &str = "KNOWLET_HOME";
const EMPTY_DIR_IGNORED_ENTRIES: &[&str] = &[".DS_Store", ".localized", "Icon\r"];
const HEALTH_TIMEOUT: Duration = Duration::from_secs(30);
// Must cover uvicorn's graceful-shutdown timeout (5s, knowlet/cli/main.py)
// plus the lifespan cleanup (drainer / scheduler / index close).
const BACKEND_STOP_GRACE: Duration = Duration::from_secs(10);
const BACKEND_START_ATTEMPTS: usize = 3;
const BACKEND_BIN_NAME: &str = "knowlet-backend";
const FRONTEND_DIST_RESOURCE: &str = "frontend-dist";
pub const BACKEND_BIN_ENV: &str = "KNOWLET_BACKEND_BIN";
pub const VAULT_ENV: &str = "KNOWLET_VAULT";
pub const DESKTOP_PARENT_PID_ENV: &str = "KNOWLET_DESKTOP_PARENT_PID";
pub const DESKTOP_LAUNCH_TOKEN_ENV: &str = "KNOWLET_DESKTOP_LAUNCH_TOKEN";
/// ADR-0030: the CLI a `knowlet` command installed from Settings → Agents
/// runs (this app's bundled sidecar), and this app's recent-vault list so
/// that command follows the vault the app has open.
pub const DESKTOP_CLI_PATH_ENV: &str = "KNOWLET_DESKTOP_CLI_PATH";
pub const DESKTOP_RECENT_VAULTS_ENV: &str = "KNOWLET_DESKTOP_RECENT_VAULTS";
const DESKTOP_BACKEND_STDIO_LOG: &str = "desktop-backend.log";

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BackendProgram {
    pub executable: PathBuf,
    pub prefix_args: Vec<String>,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum NewVaultPreviewStatus {
    Ready,
    ExistingEmpty,
    ExistingNonEmpty,
    ExistingVault,
    Invalid,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct NewVaultPreview {
    pub status: NewVaultPreviewStatus,
    pub name: String,
    pub parent: String,
    pub target: String,
    pub can_create: bool,
    pub requires_empty_dir_confirmation: bool,
    pub message: String,
    pub suggested_name: Option<String>,
}

pub fn validate_vault_dir(path: &Path) -> Result<PathBuf, String> {
    validate_vault_dir_with_home(path, knowlet_home().as_deref())
}

fn validate_vault_dir_with_home(
    path: &Path,
    knowlet_home: Option<&Path>,
) -> Result<PathBuf, String> {
    if !path.exists() {
        return Err(format!("vault path does not exist: {}", path.display()));
    }
    if !path.is_dir() {
        return Err(format!(
            "vault path must be a directory: {}",
            path.display()
        ));
    }
    let resolved = path
        .canonicalize()
        .map_err(|err| format!("failed to resolve vault path: {err}"))?;
    let marker = resolved.join(VAULT_MARKER_DIR);
    if !marker.is_dir() {
        return Err(format!(
            "selected directory is not a knowlet vault: missing {}",
            VAULT_MARKER_DIR
        ));
    }
    if is_knowlet_home(&marker, knowlet_home) {
        // Opening (or trashing) the home folder as a vault is never intended.
        return Err(format!(
            "selected directory is not a knowlet vault: {} holds Knowlet's global settings",
            marker.display()
        ));
    }
    if let Some(ancestor) = find_vault_ancestor(&resolved, knowlet_home) {
        return Err(format!(
            "nested vaults are not supported: {} is inside {}",
            resolved.display(),
            ancestor.display()
        ));
    }
    Ok(resolved)
}

pub fn preview_new_vault(parent: &Path, name: &str) -> NewVaultPreview {
    match new_vault_target_state(parent, name, knowlet_home().as_deref()) {
        Ok(state) => state.into_preview(),
        Err(message) => NewVaultPreview {
            status: NewVaultPreviewStatus::Invalid,
            name: name.trim().to_string(),
            parent: parent.display().to_string(),
            target: String::new(),
            can_create: false,
            requires_empty_dir_confirmation: false,
            message,
            suggested_name: None,
        },
    }
}

pub fn create_vault_dir(
    parent: &Path,
    name: &str,
    allow_existing_empty: bool,
) -> Result<PathBuf, String> {
    create_vault_dir_with_initializer(parent, name, allow_existing_empty, initialize_vault_layout)
}

pub fn delete_vault_local_files(path: &Path) -> Result<PathBuf, String> {
    delete_vault_local_files_with_remover(path, |vault| {
        trash::delete(vault).map_err(|err| {
            format!(
                "failed to move vault to the system trash {}: {err}",
                vault.display()
            )
        })
    })
}

pub fn delete_vault_local_files_with_remover(
    path: &Path,
    mut remover: impl FnMut(&Path) -> Result<(), String>,
) -> Result<PathBuf, String> {
    let vault = validate_vault_dir(path)?;
    remover(&vault)?;
    Ok(vault)
}

pub fn create_vault_dir_with_initializer(
    parent: &Path,
    name: &str,
    allow_existing_empty: bool,
    initializer: impl FnOnce(&Path) -> Result<(), String>,
) -> Result<PathBuf, String> {
    let state = new_vault_target_state(parent, name, knowlet_home().as_deref())?;
    match state.kind {
        NewVaultTargetKind::Ready => {
            fs::create_dir(&state.target).map_err(|err| {
                format!(
                    "failed to create vault folder {}: {err}",
                    state.target.display()
                )
            })?;
        }
        NewVaultTargetKind::ExistingEmpty => {
            if !allow_existing_empty {
                return Err(format!(
                    "target folder already exists and is empty: {}",
                    state.target.display()
                ));
            }
        }
        NewVaultTargetKind::ExistingNonEmpty => {
            return Err(format!(
                "target folder already exists and contains files: {}",
                state.target.display()
            ));
        }
        NewVaultTargetKind::ExistingVault => {
            return Err(format!(
                "target folder is already a Knowlet vault: {}",
                state.target.display()
            ));
        }
    }

    initializer(&state.target)?;
    validate_vault_dir(&state.target)
}

pub fn initialize_vault_layout(vault: &Path) -> Result<(), String> {
    let repo_root = repo_root_from_manifest()?;
    let current_exe = std::env::current_exe()
        .map_err(|err| format!("failed to resolve current executable: {err}"))?;
    let backend_program =
        resolve_backend_program(std::env::var_os(BACKEND_BIN_ENV), &current_exe, &repo_root)?;
    run_vault_init(&backend_program, vault)
}

pub fn run_vault_init(program: &BackendProgram, vault: &Path) -> Result<(), String> {
    let output = Command::new(&program.executable)
        .args(&program.prefix_args)
        .args(["vault", "init"])
        .arg(vault)
        .stdin(Stdio::null())
        .output()
        .map_err(|err| format!("failed to initialize Knowlet vault: {err}"))?;

    if output.status.success() {
        return Ok(());
    }

    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    Err(format!(
        "Knowlet vault initialization failed with status {}{}\n{}",
        output.status,
        if stdout.trim().is_empty() {
            String::new()
        } else {
            format!("\nstdout:\n{}", stdout.trim())
        },
        if stderr.trim().is_empty() {
            "stderr: <empty>".to_string()
        } else {
            format!("stderr:\n{}", stderr.trim())
        }
    ))
}

/// How a one-off CLI child launched by the desktop relates to the app's life.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CliLifetime {
    /// Exits once the app is gone (the CLI's parent-pid watchdog), so a quit
    /// does not leave it waiting in the background.
    StopWithDesktop,
    /// Runs to completion even if the app quits meanwhile.
    RunToCompletion,
}

pub fn run_backend_command(
    program: &BackendProgram,
    vault: &Path,
    args: &[String],
    lifetime: CliLifetime,
) -> Result<String, String> {
    let mut cmd = Command::new(&program.executable);
    cmd.args(&program.prefix_args)
        .args(args)
        .env(VAULT_ENV, vault)
        .stdin(Stdio::null());
    match lifetime {
        CliLifetime::StopWithDesktop => {
            cmd.env(DESKTOP_PARENT_PID_ENV, std::process::id().to_string());
        }
        CliLifetime::RunToCompletion => {
            cmd.env_remove(DESKTOP_PARENT_PID_ENV);
        }
    }
    configure_backend_process_group(&mut cmd);
    let output = cmd
        .output()
        .map_err(|err| format!("failed to run knowlet backend command: {err}"))?;
    if output.status.success() {
        return Ok(String::from_utf8_lossy(&output.stdout).to_string());
    }
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    Err(format!(
        "knowlet backend command failed with status {}{}\n{}",
        output.status,
        if stdout.trim().is_empty() {
            String::new()
        } else {
            format!("\nstdout:\n{}", stdout.trim())
        },
        if stderr.trim().is_empty() {
            "stderr: <empty>".to_string()
        } else {
            format!("stderr:\n{}", stderr.trim())
        }
    ))
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum NewVaultTargetKind {
    Ready,
    ExistingEmpty,
    ExistingNonEmpty,
    ExistingVault,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct NewVaultTargetState {
    kind: NewVaultTargetKind,
    name: String,
    parent: PathBuf,
    target: PathBuf,
    suggested_name: Option<String>,
}

impl NewVaultTargetState {
    fn into_preview(self) -> NewVaultPreview {
        let (status, can_create, requires_empty_dir_confirmation, message) = match self.kind {
            NewVaultTargetKind::Ready => (
                NewVaultPreviewStatus::Ready,
                true,
                false,
                format!("Create a new vault folder at {}", self.target.display()),
            ),
            NewVaultTargetKind::ExistingEmpty => (
                NewVaultPreviewStatus::ExistingEmpty,
                true,
                true,
                format!(
                    "The folder {} already exists and is empty. Knowlet can initialize it as a vault.",
                    self.target.display()
                ),
            ),
            NewVaultTargetKind::ExistingNonEmpty => (
                NewVaultPreviewStatus::ExistingNonEmpty,
                false,
                false,
                format!(
                    "The folder {} already exists and contains files. Choose another name or import it later.",
                    self.target.display()
                ),
            ),
            NewVaultTargetKind::ExistingVault => (
                NewVaultPreviewStatus::ExistingVault,
                false,
                false,
                format!(
                    "The folder {} is already a Knowlet vault. Open it instead.",
                    self.target.display()
                ),
            ),
        };

        NewVaultPreview {
            status,
            name: self.name,
            parent: self.parent.display().to_string(),
            target: self.target.display().to_string(),
            can_create,
            requires_empty_dir_confirmation,
            message,
            suggested_name: self.suggested_name,
        }
    }
}

fn new_vault_target_state(
    parent: &Path,
    name: &str,
    knowlet_home: Option<&Path>,
) -> Result<NewVaultTargetState, String> {
    let name = normalize_vault_name(name)?;
    if !parent.exists() {
        return Err(format!(
            "vault parent folder does not exist: {}",
            parent.display()
        ));
    }
    if !parent.is_dir() {
        return Err(format!(
            "vault parent must be a directory: {}",
            parent.display()
        ));
    }
    let parent = parent
        .canonicalize()
        .map_err(|err| format!("failed to resolve vault parent folder: {err}"))?;
    if let Some(ancestor) = vault_dir_at_or_above(&parent, knowlet_home) {
        return Err(format!(
            "nested vaults are not supported: {} is inside {}",
            parent.display(),
            ancestor.display()
        ));
    }

    let target = parent.join(&name);
    if !target.exists() {
        return Ok(NewVaultTargetState {
            kind: NewVaultTargetKind::Ready,
            name,
            parent,
            target,
            suggested_name: None,
        });
    }
    if !target.is_dir() {
        return Err(format!(
            "target vault path already exists and is not a directory: {}",
            target.display()
        ));
    }

    let target = target
        .canonicalize()
        .map_err(|err| format!("failed to resolve target vault folder: {err}"))?;
    if target.join(VAULT_MARKER_DIR).is_dir() {
        let suggested_name = suggest_available_vault_name(&parent, name.as_str());
        return Ok(NewVaultTargetState {
            kind: NewVaultTargetKind::ExistingVault,
            name,
            parent,
            target,
            suggested_name,
        });
    }
    if !directory_is_empty_for_vault(&target)? {
        let suggested_name = suggest_available_vault_name(&parent, name.as_str());
        return Ok(NewVaultTargetState {
            kind: NewVaultTargetKind::ExistingNonEmpty,
            name,
            parent,
            target,
            suggested_name,
        });
    }

    Ok(NewVaultTargetState {
        kind: NewVaultTargetKind::ExistingEmpty,
        name,
        parent,
        target,
        suggested_name: None,
    })
}

fn normalize_vault_name(name: &str) -> Result<String, String> {
    let trimmed = name.trim();
    if trimmed.is_empty() {
        return Err("vault name is required".to_string());
    }
    if trimmed == "." || trimmed == ".." {
        return Err("vault name cannot be . or ..".to_string());
    }
    if trimmed == VAULT_MARKER_DIR {
        return Err(format!("vault name cannot be {VAULT_MARKER_DIR}"));
    }
    if trimmed.contains('/') || trimmed.contains('\\') || trimmed.contains('\0') {
        return Err("vault name cannot contain path separators".to_string());
    }
    Ok(trimmed.to_string())
}

fn directory_is_empty_for_vault(path: &Path) -> Result<bool, String> {
    for entry in fs::read_dir(path)
        .map_err(|err| format!("failed to inspect folder {}: {err}", path.display()))?
    {
        let entry =
            entry.map_err(|err| format!("failed to inspect folder {}: {err}", path.display()))?;
        let name = entry.file_name();
        if EMPTY_DIR_IGNORED_ENTRIES
            .iter()
            .any(|ignored| name.to_string_lossy() == *ignored)
        {
            continue;
        }
        return Ok(false);
    }
    Ok(true)
}

fn suggest_available_vault_name(parent: &Path, base_name: &str) -> Option<String> {
    for index in 2..100 {
        let candidate = format!("{base_name} {index}");
        if !parent.join(&candidate).exists() {
            return Some(candidate);
        }
    }
    None
}

fn vault_dir_at_or_above(path: &Path, knowlet_home: Option<&Path>) -> Option<PathBuf> {
    path.ancestors()
        .find(|candidate| is_initialized_vault(candidate, knowlet_home))
        .map(Path::to_path_buf)
}

fn find_vault_ancestor(path: &Path, knowlet_home: Option<&Path>) -> Option<PathBuf> {
    vault_dir_at_or_above(path.parent()?, knowlet_home)
}

/// Whether an enclosing folder is a vault for the nested-vault check. A bare
/// `.knowlet/` is not enough: the documented global settings dir
/// `~/.knowlet/` (wiki_schema.md) would make every vault under the home
/// folder look nested. `knowlet vault init` always writes these files.
fn is_initialized_vault(dir: &Path, knowlet_home: Option<&Path>) -> bool {
    let marker = dir.join(VAULT_MARKER_DIR);
    marker.is_dir()
        && VAULT_STATE_FILES
            .iter()
            .any(|file| marker.join(file).is_file())
        && !is_knowlet_home(&marker, knowlet_home)
}

fn is_knowlet_home(marker: &Path, knowlet_home: Option<&Path>) -> bool {
    let Some(home) = knowlet_home.and_then(|home| home.canonicalize().ok()) else {
        return false;
    };
    marker.canonicalize().is_ok_and(|marker| marker == home)
}

/// Mirrors `knowlet_home()` in knowlet/core/ai/layers.py.
fn knowlet_home() -> Option<PathBuf> {
    knowlet_home_from(std::env::var_os(KNOWLET_HOME_ENV), std::env::var_os("HOME"))
}

fn knowlet_home_from(knowlet_home: Option<OsString>, home: Option<OsString>) -> Option<PathBuf> {
    let home = home.filter(|value| !value.is_empty()).map(PathBuf::from);
    let Some(knowlet_home) = knowlet_home.filter(|value| !value.is_empty()) else {
        return home.map(|home| home.join(VAULT_MARKER_DIR));
    };
    let knowlet_home = PathBuf::from(knowlet_home);
    // Python's Path.expanduser(): a leading `~` component means $HOME.
    match knowlet_home.strip_prefix("~") {
        Ok(rest) => home.map(|home| home.join(rest)),
        Err(_) => Some(knowlet_home),
    }
}

pub fn find_available_port() -> Result<u16, String> {
    let listener = TcpListener::bind((LOOPBACK_HOST, 0))
        .map_err(|err| format!("failed to bind loopback port: {err}"))?;
    let port = listener
        .local_addr()
        .map_err(|err| format!("failed to read loopback port: {err}"))?
        .port();
    drop(listener);
    Ok(port)
}

/// Port for one backend start attempt: the install's preferred port while it
/// is free (it keeps the page origin, and so localStorage, stable), else a
/// fresh one. A retry means something took the port between the probe and
/// the backend's bind, so it always gets a fresh port.
pub fn choose_backend_port(
    preferred: Option<u16>,
    attempt: usize,
    port_is_free: impl FnOnce(u16) -> bool,
    fresh_port: impl FnOnce() -> Result<u16, String>,
) -> Result<u16, String> {
    match preferred {
        Some(port) if attempt == 1 && port_is_free(port) => Ok(port),
        _ => fresh_port(),
    }
}

pub fn loopback_port_is_free(port: u16) -> bool {
    TcpListener::bind((LOOPBACK_HOST, port)).is_ok()
}

pub fn backend_url(port: u16) -> String {
    format!("http://{LOOPBACK_HOST}:{port}")
}

pub fn resolve_startup_vault(
    env_vault: Option<OsString>,
    pick_folder: impl FnOnce() -> Option<PathBuf>,
) -> Result<PathBuf, String> {
    if let Some(path) = env_vault {
        return validate_vault_dir(&PathBuf::from(path));
    }

    let Some(path) = pick_folder() else {
        return Err("no Knowlet vault selected".to_string());
    };
    validate_vault_dir(&path)
}

pub fn validate_frontend_dist(path: &Path) -> Result<PathBuf, String> {
    let index = path.join("index.html");
    if !index.is_file() {
        return Err(format!(
            "frontend dist is missing index.html: {}",
            path.display()
        ));
    }
    path.canonicalize()
        .map_err(|err| format!("failed to resolve frontend dist path: {err}"))
}

pub fn bundled_frontend_dist_from_exe(current_exe: &Path) -> Option<PathBuf> {
    current_exe
        .parent()
        .and_then(Path::parent)
        .map(|contents_dir| contents_dir.join("Resources").join(FRONTEND_DIST_RESOURCE))
}

pub fn resolve_frontend_dist(current_exe: &Path, dev_dist: &Path) -> Result<PathBuf, String> {
    if let Some(bundled) = bundled_frontend_dist_from_exe(current_exe) {
        if bundled.join("index.html").is_file() {
            return validate_frontend_dist(&bundled);
        }
    }
    validate_frontend_dist(dev_dist)
}

pub fn bundled_backend_path_from_exe(current_exe: &Path) -> Option<PathBuf> {
    current_exe
        .parent()
        .map(|macos_dir| macos_dir.join(BACKEND_BIN_NAME))
}

pub fn resolve_backend_program(
    override_bin: Option<OsString>,
    current_exe: &Path,
    repo_root: &Path,
) -> Result<BackendProgram, String> {
    if let Some(path) = override_bin {
        return Ok(BackendProgram {
            executable: PathBuf::from(path),
            prefix_args: Vec::new(),
        });
    }

    if let Some(bundled) = bundled_backend_path_from_exe(current_exe) {
        if bundled.is_file() {
            return Ok(BackendProgram {
                executable: bundled,
                prefix_args: Vec::new(),
            });
        }
    }

    Ok(BackendProgram {
        executable: PathBuf::from("uv"),
        prefix_args: vec![
            "run".to_string(),
            "--directory".to_string(),
            repo_root
                .to_str()
                .ok_or_else(|| "repository path is not valid UTF-8".to_string())?
                .to_string(),
            "knowlet".to_string(),
        ],
    })
}

pub fn repo_root_from_manifest() -> Result<PathBuf, String> {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(Path::parent)
        .ok_or_else(|| "failed to resolve repository root".to_string())
        .map(Path::to_path_buf)
}

/// Environment that lets the backend set up the `knowlet` command for
/// external agents. The CLI path is only known when the backend is a
/// standalone binary (the bundled sidecar), not `uv run …` in dev.
pub fn agent_cli_env(
    program: &BackendProgram,
    recent_vaults: Option<&Path>,
) -> Vec<(&'static str, OsString)> {
    let mut env = Vec::new();
    if program.prefix_args.is_empty() {
        env.push((DESKTOP_CLI_PATH_ENV, program.executable.clone().into_os_string()));
    }
    if let Some(path) = recent_vaults {
        env.push((DESKTOP_RECENT_VAULTS_ENV, path.as_os_str().to_os_string()));
    }
    env
}

fn spawn_backend(
    program: &BackendProgram,
    vault: &Path,
    frontend_dist: &Path,
    port: u16,
    log_path: &Path,
    launch_token: &str,
    recent_vaults: Option<&Path>,
) -> Result<Child, String> {
    reset_backend_stdio_log(log_path)?;
    let stdout_log = open_backend_stdio_log(log_path)?;
    let stderr_log = open_backend_stdio_log(log_path)?;

    let mut cmd = Command::new(&program.executable);
    cmd.args(&program.prefix_args)
        .args(["web", "--host", LOOPBACK_HOST, "--port", &port.to_string()])
        .env("KNOWLET_VAULT", vault)
        .env("KNOWLET_FRONTEND_DIST", frontend_dist)
        .env(DESKTOP_PARENT_PID_ENV, std::process::id().to_string())
        .env(DESKTOP_LAUNCH_TOKEN_ENV, launch_token)
        .envs(agent_cli_env(program, recent_vaults))
        .stdin(Stdio::null())
        .stdout(Stdio::from(stdout_log))
        .stderr(Stdio::from(stderr_log));
    configure_backend_process_group(&mut cmd);
    cmd.spawn()
        .map_err(|err| format!("failed to start knowlet backend: {err}"))
}

/// The port probe releases the port before the sidecar binds it, so another
/// process can take it in that window; the backend then exits with
/// a bind error and a fresh port is worth one more try.
fn should_retry_backend_start(attempt: usize, exited: bool, log_tail: &str) -> bool {
    attempt < BACKEND_START_ATTEMPTS
        && exited
        && log_tail
            .to_ascii_lowercase()
            .contains("address already in use")
}

/// Starts the backend as the leader of its own process group so the whole
/// tree can be signalled: the universal launcher execs a PyInstaller
/// bootloader, and whatever child processes the server starts must go
/// down with it. (Older onefile builds forked the real server from the
/// bootloader, where signalling one pid left the server running.)
pub fn configure_backend_process_group(cmd: &mut Command) {
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    #[cfg(not(unix))]
    let _ = cmd;
}

/// Stops a backend started with [`configure_backend_process_group`]: SIGTERM
/// to the whole group so the Python server shuts down gracefully, wait until
/// every member has exited (the leader may go first, e.g. `uv run` in dev or a
/// crashed bootloader), then SIGKILL whatever is left after `grace`.
pub fn terminate_backend_process(child: &mut Child, grace: Duration) {
    #[cfg(unix)]
    {
        let group = child.id();
        process_group::signal(group, process_group::SIGTERM);
        let deadline = Instant::now() + grace;
        loop {
            // try_wait also reaps the leader, so a zombie leader does not keep
            // the group looking alive.
            let leader_running = matches!(child.try_wait(), Ok(None));
            if (!leader_running && !process_group::has_members(group)) || Instant::now() >= deadline
            {
                break;
            }
            thread::sleep(Duration::from_millis(50));
        }
        process_group::signal(group, process_group::SIGKILL);
    }
    #[cfg(not(unix))]
    {
        let _ = grace;
        let _ = child.kill();
    }
    let _ = child.wait();
}

#[cfg(unix)]
mod process_group {
    // POSIX-specified numbers, identical on macOS and Linux.
    pub const SIGTERM: i32 = 15;
    pub const SIGKILL: i32 = 9;

    extern "C" {
        fn kill(pid: i32, sig: i32) -> i32;
    }

    pub fn signal(group: u32, sig: i32) {
        let _ = send(group, sig);
    }

    /// Signal 0 only checks whether any process is still in the group.
    pub fn has_members(group: u32) -> bool {
        send(group, 0)
    }

    fn send(group: u32, sig: i32) -> bool {
        let Ok(group) = i32::try_from(group) else {
            return false;
        };
        // kill(0|-1, ..) would address our own group / every process.
        if group <= 1 {
            return false;
        }
        // A negative pid addresses every member of that process group.
        // SAFETY: kill(2) has no memory-safety preconditions.
        unsafe { kill(-group, sig) == 0 }
    }
}

pub struct BackendProcess {
    child: Option<Child>,
    pub port: u16,
    pub url: String,
    pub vault: PathBuf,
    pub log_path: PathBuf,
}

impl BackendProcess {
    pub fn start(
        vault: PathBuf,
        frontend_dist: PathBuf,
        preferred_port: Option<u16>,
        recent_vaults: Option<&Path>,
    ) -> Result<Self, String> {
        let vault = validate_vault_dir(&vault)?;
        let frontend_dist = validate_frontend_dist(&frontend_dist)?;
        let repo_root = repo_root_from_manifest()?;
        let current_exe = std::env::current_exe()
            .map_err(|err| format!("failed to resolve current executable: {err}"))?;
        let backend_program =
            resolve_backend_program(std::env::var_os(BACKEND_BIN_ENV), &current_exe, &repo_root)?;
        let log_path = desktop_backend_log_path(&vault);

        let mut attempt = 1;
        loop {
            let port = choose_backend_port(
                preferred_port,
                attempt,
                loopback_port_is_free,
                find_available_port,
            )?;
            let launch_token = new_launch_token();
            let mut child = spawn_backend(
                &backend_program,
                &vault,
                &frontend_dist,
                port,
                &log_path,
                &launch_token,
                recent_vaults,
            )?;
            match wait_for_backend_health(
                &mut child,
                port,
                HEALTH_TIMEOUT,
                &log_path,
                &launch_token,
            ) {
                Ok(()) => {
                    return Ok(Self {
                        child: Some(child),
                        port,
                        url: backend_url(port),
                        vault,
                        log_path,
                    });
                }
                Err(err) => {
                    let exited = matches!(child.try_wait(), Ok(Some(_)));
                    terminate_backend_process(&mut child, BACKEND_STOP_GRACE);
                    if !should_retry_backend_start(attempt, exited, &read_log_tail(&log_path, 20)) {
                        return Err(err);
                    }
                    attempt += 1;
                }
            }
        }
    }

    /// Idempotent: the child is taken on the first call so a later stop (or
    /// Drop) never signals a process group id that may have been reused.
    pub fn stop(&mut self) {
        if let Some(mut child) = self.child.take() {
            terminate_backend_process(&mut child, BACKEND_STOP_GRACE);
        }
    }
}

impl Drop for BackendProcess {
    fn drop(&mut self) {
        self.stop();
    }
}

pub fn desktop_backend_log_path(vault: &Path) -> PathBuf {
    vault.join(VAULT_MARKER_DIR).join(DESKTOP_BACKEND_STDIO_LOG)
}

fn reset_backend_stdio_log(path: &Path) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|err| {
            format!(
                "failed to create desktop backend log directory {}: {err}",
                parent.display()
            )
        })?;
    }
    OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(true)
        .open(path)
        .map(|_| ())
        .map_err(|err| {
            format!(
                "failed to reset desktop backend log {}: {err}",
                path.display()
            )
        })
}

fn open_backend_stdio_log(path: &Path) -> Result<File, String> {
    OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .map_err(|err| {
            format!(
                "failed to open desktop backend log {}: {err}",
                path.display()
            )
        })
}

pub fn wait_for_backend_health(
    child: &mut Child,
    port: u16,
    timeout: Duration,
    log_path: &Path,
    launch_token: &str,
) -> Result<(), String> {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if health_check(port, Some(launch_token)) {
            return Ok(());
        }
        match child.try_wait() {
            Ok(Some(status)) => {
                return Err(format!(
                    "knowlet backend exited before health check passed ({status}){}",
                    backend_log_hint(log_path)
                ));
            }
            Ok(None) => {}
            Err(err) => {
                return Err(format!(
                    "failed to observe knowlet backend process: {err}{}",
                    backend_log_hint(log_path)
                ));
            }
        }
        thread::sleep(Duration::from_millis(150));
    }
    Err(format!(
        "knowlet backend health check did not pass at http://{LOOPBACK_HOST}:{port}/api/health within {}s{}",
        timeout.as_secs(),
        backend_log_hint(log_path)
    ))
}

pub fn wait_for_health(port: u16, timeout: Duration) -> Result<(), String> {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if health_check(port, None) {
            return Ok(());
        }
        thread::sleep(Duration::from_millis(150));
    }
    Err(format!(
        "knowlet backend health check did not pass at http://{LOOPBACK_HOST}:{port}/api/health within {}s",
        timeout.as_secs()
    ))
}

fn backend_log_hint(log_path: &Path) -> String {
    let tail = read_log_tail(log_path, 20);
    if tail.is_empty() {
        format!("\nBackend log: {}", log_path.display())
    } else {
        format!(
            "\nBackend log: {}\nRecent backend log:\n{}",
            log_path.display(),
            tail
        )
    }
}

pub fn read_log_tail(path: &Path, max_lines: usize) -> String {
    let Ok(content) = fs::read_to_string(path) else {
        return String::new();
    };
    let mut lines = content.lines().rev().take(max_lines).collect::<Vec<_>>();
    lines.reverse();
    lines.join("\n")
}

/// 128-bit random hex token handed to one sidecar launch. The sidecar echoes
/// it from /api/health, so an unrelated local service that happens to answer
/// 200 on the probed port is never mistaken for our backend.
pub fn new_launch_token() -> String {
    let mut bytes = [0_u8; 16];
    let from_os = File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut bytes))
        .is_ok();
    if !from_os {
        use std::collections::hash_map::RandomState;
        use std::hash::{BuildHasher, Hasher};
        for (i, chunk) in bytes.chunks_mut(8).enumerate() {
            let mut hasher = RandomState::new().build_hasher();
            hasher.write_u32(std::process::id());
            hasher.write_usize(i);
            chunk.copy_from_slice(&hasher.finish().to_le_bytes());
        }
    }
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn health_check(port: u16, launch_token: Option<&str>) -> bool {
    let Ok(mut stream) = TcpStream::connect((LOOPBACK_HOST, port)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(500)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(500)));
    let request = format!(
        "GET /api/health HTTP/1.1\r\nHost: {LOOPBACK_HOST}:{port}\r\nConnection: close\r\n\r\n"
    );
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }

    let mut response = Vec::new();
    let mut buf = [0_u8; 4096];
    loop {
        match stream.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => {
                response.extend_from_slice(&buf[..n]);
                if response.len() > 64 * 1024 {
                    return false;
                }
            }
            Err(_) if !response.is_empty() => break,
            Err(_) => return false,
        }
    }
    let text = String::from_utf8_lossy(&response);
    if !(text.starts_with("HTTP/1.1 200") || text.starts_with("HTTP/1.0 200")) {
        return false;
    }
    let Some(expected) = launch_token else {
        return true;
    };
    let Some((_, body)) = text.split_once("\r\n\r\n") else {
        return false;
    };
    serde_json::from_str::<serde_json::Value>(body)
        .ok()
        .and_then(|doc| doc.get("launch_token")?.as_str().map(|t| t == expected))
        .unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use std::ffi::OsString;
    use std::fs;
    use std::net::TcpListener;
    use std::path::{Path, PathBuf};
    use std::process::{Command, Stdio};
    use std::time::{Duration, Instant};

    use tempfile::tempdir;

    #[cfg(unix)]
    fn spawn_backend_like_tree(script: &str, pid_file: &Path) -> std::process::Child {
        // Mirrors the PyInstaller onefile layout: the spawned process is a
        // bootloader that forks the real server and waits for it.
        let mut cmd = Command::new("sh");
        cmd.arg("-c")
            .arg(script.replace("PID_FILE", &pid_file.display().to_string()))
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        super::configure_backend_process_group(&mut cmd);
        let child = cmd.spawn().unwrap();
        let deadline = Instant::now() + Duration::from_secs(5);
        while Instant::now() < deadline {
            if fs::read_to_string(pid_file).is_ok_and(|raw| raw.trim().parse::<u32>().is_ok()) {
                return child;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        panic!("backend-like process tree did not report its child pid");
    }

    #[cfg(unix)]
    fn read_pid(pid_file: &Path) -> u32 {
        fs::read_to_string(pid_file)
            .unwrap()
            .trim()
            .parse()
            .unwrap()
    }

    #[cfg(unix)]
    fn process_is_running(pid: u32) -> bool {
        // `ps` reports zombies (already dead, awaiting reaping by launchd/init)
        // with a Z state; only a non-zombie entry counts as still running.
        let output = Command::new("ps")
            .args(["-o", "stat=", "-p", &pid.to_string()])
            .output()
            .unwrap();
        let stat = String::from_utf8_lossy(&output.stdout);
        output.status.success() && !stat.trim().is_empty() && !stat.trim().starts_with('Z')
    }

    #[cfg(unix)]
    fn wait_until_gone(pid: u32, timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            if !process_is_running(pid) {
                return true;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        false
    }

    /// Cleanup for a failed assertion only: once the pid is gone it may be
    /// reused by a process from a test running in parallel.
    #[cfg(unix)]
    fn kill_if_outlived(pid: u32, gone: bool) {
        if !gone {
            let _ = Command::new("kill").args(["-9", &pid.to_string()]).status();
        }
    }

    /// Runs a fake backend CLI that reports the parent pid it was handed, its
    /// process group and its own pid.
    #[cfg(unix)]
    fn run_cli_probe(lifetime: super::CliLifetime) -> (String, u32, u32) {
        let dir = tempdir().unwrap();
        let program = super::BackendProgram {
            executable: "sh".into(),
            prefix_args: vec![
                "-c".to_string(),
                "printf '%s %s %s' \"${KNOWLET_DESKTOP_PARENT_PID:-none}\" \
                 \"$(ps -o pgid= -p $$ | tr -d ' ')\" \"$$\""
                    .to_string(),
            ],
        };

        let out = super::run_backend_command(
            &program,
            dir.path(),
            &["sync".to_string(), "connect".to_string()],
            lifetime,
        )
        .unwrap();

        let mut fields = out.split_whitespace();
        let parent = fields.next().unwrap().to_string();
        let group = fields.next().unwrap().parse().unwrap();
        let pid = fields.next().unwrap().parse().unwrap();
        (parent, group, pid)
    }

    #[cfg(unix)]
    #[test]
    fn cli_commands_tied_to_the_desktop_get_its_pid_and_their_own_group() {
        // `sync connect` waits up to 5 minutes for OAuth; with the app's pid
        // the CLI watchdog ends it once the app quits, and its own process
        // group lets the whole PyInstaller tree be signalled.
        let (parent, group, pid) = run_cli_probe(super::CliLifetime::StopWithDesktop);

        assert_eq!(parent, std::process::id().to_string());
        assert_eq!(group, pid, "CLI child must lead its own process group");
    }

    #[cfg(unix)]
    #[test]
    fn cli_commands_that_must_finish_are_not_tied_to_the_desktop() {
        let (parent, group, pid) = run_cli_probe(super::CliLifetime::RunToCompletion);

        assert_eq!(parent, "none");
        assert_eq!(group, pid);
    }

    #[test]
    fn backend_start_retries_only_when_the_probed_port_was_taken() {
        let uvicorn_bind_error = "ERROR:    [Errno 48] error while attempting to bind on address \
            ('127.0.0.1', 54321): address already in use";

        assert!(super::should_retry_backend_start(
            1,
            true,
            uvicorn_bind_error
        ));
        assert!(super::should_retry_backend_start(
            1,
            true,
            "OSError: [Errno 48] Address already in use"
        ));
        // Still running (health timeout) or a different crash: no retry.
        assert!(!super::should_retry_backend_start(
            1,
            false,
            uvicorn_bind_error
        ));
        assert!(!super::should_retry_backend_start(
            1,
            true,
            "Traceback: index corrupt"
        ));
        // Bounded attempts.
        assert!(!super::should_retry_backend_start(
            super::BACKEND_START_ATTEMPTS,
            true,
            uvicorn_bind_error
        ));
    }

    #[cfg(unix)]
    #[test]
    fn stopping_backend_terminates_the_forked_server_process() {
        let dir = tempdir().unwrap();
        let pid_file = dir.path().join("server.pid");
        let mut child = spawn_backend_like_tree("sleep 30 & echo $! > 'PID_FILE'; wait", &pid_file);
        let server = read_pid(&pid_file);

        super::terminate_backend_process(&mut child, Duration::from_secs(5));

        let gone = wait_until_gone(server, Duration::from_secs(3));
        kill_if_outlived(server, gone);
        assert!(
            gone,
            "the forked server process outlived the stopped backend"
        );
    }

    #[cfg(unix)]
    #[test]
    fn stopping_backend_asks_for_graceful_shutdown_first() {
        let dir = tempdir().unwrap();
        let pid_file = dir.path().join("server.pid");
        let marker = dir.path().join("graceful");
        let script = format!(
            "(trap 'echo graceful > \"{}\"; exit 0' TERM; while :; do sleep 1; done) & \
             echo $! > 'PID_FILE'; wait",
            marker.display()
        );
        let mut child = spawn_backend_like_tree(&script, &pid_file);
        let server = read_pid(&pid_file);

        super::terminate_backend_process(&mut child, Duration::from_secs(5));

        let gone = wait_until_gone(server, Duration::from_secs(3));
        kill_if_outlived(server, gone);
        assert!(
            gone,
            "the forked server process outlived the stopped backend"
        );
        assert_eq!(
            fs::read_to_string(&marker).unwrap_or_default().trim(),
            "graceful",
            "the backend must receive SIGTERM (graceful shutdown) before any SIGKILL"
        );
    }

    #[cfg(unix)]
    #[test]
    fn stopping_backend_force_kills_a_tree_that_ignores_sigterm() {
        let dir = tempdir().unwrap();
        let pid_file = dir.path().join("server.pid");
        let mut child = spawn_backend_like_tree(
            "trap '' TERM; sleep 30 & echo $! > 'PID_FILE'; wait",
            &pid_file,
        );
        let server = read_pid(&pid_file);
        let started = Instant::now();

        super::terminate_backend_process(&mut child, Duration::from_millis(300));

        let gone = wait_until_gone(server, Duration::from_secs(3));
        kill_if_outlived(server, gone);
        assert!(
            gone,
            "a server ignoring SIGTERM must be killed once the grace period ends"
        );
        assert!(started.elapsed() < Duration::from_secs(3));
    }

    #[test]
    fn accepts_directory_with_knowlet_marker() {
        let dir = tempdir().unwrap();
        fs::create_dir(dir.path().join(".knowlet")).unwrap();

        let vault = super::validate_vault_dir(dir.path()).unwrap();

        assert_eq!(vault, dir.path().canonicalize().unwrap());
    }

    #[test]
    fn rejects_nested_vault_when_opening_existing_vault() {
        let dir = tempdir().unwrap();
        let outer = dir.path().join("outer");
        let inner = outer.join("inner");
        make_initialized_vault(&outer);
        fs::create_dir_all(inner.join(".knowlet")).unwrap();

        let err = super::validate_vault_dir(&inner).unwrap_err();

        assert!(err.contains("nested"));
        assert!(err.contains("outer"));
    }

    /// A temp stand-in for the user's home folder holding the documented
    /// global settings dir `~/.knowlet/` (wiki_schema.md only, no vault state).
    fn home_with_global_knowlet_dir(root: &Path) -> std::path::PathBuf {
        let home = root.join("home");
        fs::create_dir_all(home.join(".knowlet")).unwrap();
        fs::write(home.join(".knowlet").join("wiki_schema.md"), "# global").unwrap();
        home
    }

    fn make_initialized_vault(path: &Path) {
        fs::create_dir_all(path.join(".knowlet")).unwrap();
        fs::write(path.join(".knowlet").join("config.toml"), "").unwrap();
    }

    #[test]
    fn vault_under_home_with_global_knowlet_dir_is_not_nested() {
        let dir = tempdir().unwrap();
        let home = home_with_global_knowlet_dir(dir.path());
        let vault = home.join("Documents").join("Notes");
        make_initialized_vault(&vault);

        let opened = super::validate_vault_dir(&vault).unwrap();

        assert_eq!(opened, vault.canonicalize().unwrap());
    }

    #[test]
    fn new_vault_under_home_with_global_knowlet_dir_can_be_created() {
        let dir = tempdir().unwrap();
        let home = home_with_global_knowlet_dir(dir.path());
        let documents = home.join("Documents");
        fs::create_dir_all(&documents).unwrap();

        let preview = super::preview_new_vault(&documents, "Notes");

        assert_eq!(
            preview.status,
            super::NewVaultPreviewStatus::Ready,
            "{}",
            preview.message
        );
        assert!(preview.can_create);
    }

    #[test]
    fn knowlet_home_is_never_an_enclosing_vault() {
        // Even a ~/.knowlet that happens to hold a config.toml is the global
        // settings dir, not a vault around everything in the home folder.
        let dir = tempdir().unwrap();
        let home = dir.path().join("home");
        make_initialized_vault(&home);
        let knowlet_home = home.join(".knowlet");
        let vault = home.join("Documents").join("Notes");
        make_initialized_vault(&vault);

        let opened = super::validate_vault_dir_with_home(&vault, Some(&knowlet_home)).unwrap();
        let state =
            super::new_vault_target_state(&home.join("Documents"), "Research", Some(&knowlet_home))
                .unwrap();

        assert_eq!(opened, vault.canonicalize().unwrap());
        assert_eq!(state.kind, super::NewVaultTargetKind::Ready);
    }

    #[test]
    fn home_folder_itself_is_not_a_vault() {
        let dir = tempdir().unwrap();
        let home = home_with_global_knowlet_dir(dir.path());

        let err =
            super::validate_vault_dir_with_home(&home, Some(&home.join(".knowlet"))).unwrap_err();

        assert!(err.contains("not a knowlet vault"), "{err}");
    }

    #[test]
    fn knowlet_home_follows_the_cli_resolution() {
        let resolve = |knowlet_home: Option<&str>, home: Option<&str>| {
            super::knowlet_home_from(knowlet_home.map(Into::into), home.map(Into::into))
        };

        assert_eq!(
            resolve(None, Some("/Users/x")),
            Some("/Users/x/.knowlet".into())
        );
        assert_eq!(
            resolve(Some(""), Some("/Users/x")),
            Some("/Users/x/.knowlet".into())
        );
        assert_eq!(
            resolve(Some("/opt/knowlet"), Some("/Users/x")),
            Some("/opt/knowlet".into())
        );
        assert_eq!(
            resolve(Some("~/config/knowlet"), Some("/Users/x")),
            Some("/Users/x/config/knowlet".into())
        );
        assert_eq!(resolve(None, None), None);
    }

    #[test]
    fn rejects_directory_without_knowlet_marker() {
        let dir = tempdir().unwrap();

        let err = super::validate_vault_dir(dir.path()).unwrap_err();

        assert!(err.contains(".knowlet"));
    }

    #[test]
    fn desktop_backend_log_path_lives_under_vault_state() {
        let dir = tempdir().unwrap();

        assert_eq!(
            super::desktop_backend_log_path(dir.path()),
            dir.path().join(".knowlet").join("desktop-backend.log")
        );
    }

    #[test]
    fn read_log_tail_returns_recent_lines() {
        let dir = tempdir().unwrap();
        let log = dir.path().join("backend.log");
        fs::write(&log, "one\ntwo\nthree\nfour\n").unwrap();

        assert_eq!(super::read_log_tail(&log, 2), "three\nfour");
    }

    #[test]
    fn reset_backend_stdio_log_truncates_previous_launch() {
        let dir = tempdir().unwrap();
        let log = dir.path().join(".knowlet").join("desktop-backend.log");
        fs::create_dir_all(log.parent().unwrap()).unwrap();
        fs::write(&log, "old launch\n").unwrap();

        super::reset_backend_stdio_log(&log).unwrap();

        assert_eq!(fs::read_to_string(&log).unwrap(), "");
    }

    #[cfg(unix)]
    #[test]
    fn backend_health_reports_child_exit_with_log_tail() {
        let dir = tempdir().unwrap();
        let log = dir.path().join("backend.log");
        let stdout = super::open_backend_stdio_log(&log).unwrap();
        let stderr = super::open_backend_stdio_log(&log).unwrap();
        let mut child = Command::new("sh")
            .arg("-c")
            .arg("echo backend exploded; exit 42")
            .stdout(Stdio::from(stdout))
            .stderr(Stdio::from(stderr))
            .spawn()
            .unwrap();
        let port = super::find_available_port().unwrap();

        let err =
            super::wait_for_backend_health(&mut child, port, Duration::from_secs(1), &log, "t")
                .unwrap_err();

        assert!(err.contains("exited before health check passed"));
        assert!(err.contains("backend exploded"));
        assert!(err.contains("backend.log"));
    }

    #[test]
    fn rejects_file_path_as_vault() {
        let dir = tempdir().unwrap();
        let file = dir.path().join("note.md");
        fs::write(&file, "# note").unwrap();

        let err = super::validate_vault_dir(&file).unwrap_err();

        assert!(err.contains("directory"));
    }

    #[test]
    fn finds_available_loopback_port() {
        let (port, listener) = (0..10)
            .find_map(|_| {
                let port = super::find_available_port().unwrap();
                TcpListener::bind(("127.0.0.1", port))
                    .ok()
                    .map(|listener| (port, listener))
            })
            .expect("find_available_port should return a bindable loopback port");

        assert_eq!(listener.local_addr().unwrap().port(), port);
    }

    #[test]
    fn backend_start_prefers_the_remembered_port_while_it_is_free() {
        let fresh = || Ok(40000);

        assert_eq!(
            super::choose_backend_port(Some(51234), 1, |_| true, fresh),
            Ok(51234)
        );
        assert_eq!(
            super::choose_backend_port(Some(51234), 1, |_| false, fresh),
            Ok(40000)
        );
        assert_eq!(
            super::choose_backend_port(None, 1, |_| true, fresh),
            Ok(40000)
        );
        // A retry means something took the port between probe and bind.
        assert_eq!(
            super::choose_backend_port(Some(51234), 2, |_| true, fresh),
            Ok(40000)
        );
    }

    #[test]
    fn backend_port_probe_sees_a_bound_port_as_taken() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let taken = listener.local_addr().unwrap().port();

        assert!(!super::loopback_port_is_free(taken));
        drop(listener);
        assert!(super::loopback_port_is_free(taken));
    }

    #[test]
    fn builds_backend_url_from_port() {
        assert_eq!(
            super::backend_url(8765),
            "http://127.0.0.1:8765".to_string()
        );
    }

    #[test]
    fn wait_for_health_rejects_bound_port_without_http_200() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let _ = std::io::Write::write_all(
                    &mut stream,
                    b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n",
                );
            }
        });

        let err = super::wait_for_health(port, Duration::from_millis(250)).unwrap_err();

        assert!(err.contains("health"));
    }

    #[test]
    fn wait_for_health_accepts_http_200() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let _ = std::io::Write::write_all(
                    &mut stream,
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}",
                );
            }
        });

        super::wait_for_health(port, Duration::from_secs(1)).unwrap();
    }

    fn serve_once(response: &'static [u8]) -> u16 {
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        let port = listener.local_addr().unwrap().port();
        std::thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut buf = [0_u8; 1024];
                let _ = std::io::Read::read(&mut stream, &mut buf);
                let _ = std::io::Write::write_all(&mut stream, response);
            }
        });
        port
    }

    #[test]
    fn backend_health_rejects_foreign_service_without_launch_token() {
        let dir = tempdir().unwrap();
        let log = dir.path().join("backend.log");
        let port = serve_once(
            b"HTTP/1.1 200 OK\r\nContent-Length: 15\r\nConnection: close\r\n\r\n{\"status\":\"ok\"}",
        );
        let mut child = Command::new("sleep").arg("5").spawn().unwrap();

        let result = super::wait_for_backend_health(
            &mut child,
            port,
            Duration::from_millis(600),
            &log,
            "0123456789abcdef0123456789abcdef",
        );
        let _ = child.kill();
        let _ = child.wait();

        assert!(result.unwrap_err().contains("health"));
    }

    #[test]
    fn backend_health_accepts_matching_launch_token() {
        let dir = tempdir().unwrap();
        let log = dir.path().join("backend.log");
        let port = serve_once(
            b"HTTP/1.1 200 OK\r\nContent-Length: 65\r\nConnection: close\r\n\r\n{\"status\":\"ok\",\"launch_token\":\"0123456789abcdef0123456789abcdef\"}",
        );
        let mut child = Command::new("sleep").arg("5").spawn().unwrap();

        let result = super::wait_for_backend_health(
            &mut child,
            port,
            Duration::from_secs(2),
            &log,
            "0123456789abcdef0123456789abcdef",
        );
        let _ = child.kill();
        let _ = child.wait();

        result.unwrap();
    }

    #[test]
    fn launch_tokens_are_random_hex() {
        let a = super::new_launch_token();
        let b = super::new_launch_token();

        assert_eq!(a.len(), 32);
        assert!(a.chars().all(|c| c.is_ascii_hexdigit()));
        assert_ne!(a, b);
    }

    #[test]
    fn startup_vault_prefers_environment_value() {
        let dir = tempdir().unwrap();
        fs::create_dir(dir.path().join(".knowlet")).unwrap();

        let vault = super::resolve_startup_vault(Some(dir.path().into()), || {
            panic!("folder picker should not run when KNOWLET_VAULT is present")
        })
        .unwrap();

        assert_eq!(vault, dir.path().canonicalize().unwrap());
    }

    #[test]
    fn startup_vault_uses_selected_folder_without_environment_value() {
        let dir = tempdir().unwrap();
        fs::create_dir(dir.path().join(".knowlet")).unwrap();

        let vault = super::resolve_startup_vault(None, || Some(dir.path().to_path_buf())).unwrap();

        assert_eq!(vault, dir.path().canonicalize().unwrap());
    }

    #[test]
    fn startup_vault_rejects_selected_non_vault_folder() {
        let dir = tempdir().unwrap();

        let err =
            super::resolve_startup_vault(None, || Some(dir.path().to_path_buf())).unwrap_err();

        assert!(err.contains(".knowlet"));
    }

    #[test]
    fn creates_new_vault_in_fresh_child_directory() {
        let dir = tempdir().unwrap();
        let mut initialized = false;

        let vault =
            super::create_vault_dir_with_initializer(dir.path(), "Research", false, |target| {
                initialized = true;
                assert_eq!(
                    target.file_name().and_then(|name| name.to_str()),
                    Some("Research")
                );
                fs::create_dir_all(target.join(".knowlet")).unwrap();
                Ok(())
            })
            .unwrap();

        assert!(initialized);
        assert_eq!(vault, dir.path().join("Research").canonicalize().unwrap());
        assert!(vault.join(".knowlet").is_dir());
    }

    #[test]
    fn reuses_existing_empty_directory_only_after_confirmation() {
        let dir = tempdir().unwrap();
        let target = dir.path().join("B");
        fs::create_dir(&target).unwrap();

        let preview = super::preview_new_vault(dir.path(), "B");
        assert_eq!(preview.status, super::NewVaultPreviewStatus::ExistingEmpty);
        assert!(preview.can_create);
        assert!(preview.requires_empty_dir_confirmation);

        let err = super::create_vault_dir_with_initializer(dir.path(), "B", false, |_| Ok(()))
            .unwrap_err();
        assert!(err.contains("empty"));
        assert!(!target.join(".knowlet").exists());

        let vault = super::create_vault_dir_with_initializer(dir.path(), "B", true, |target| {
            fs::create_dir_all(target.join(".knowlet")).unwrap();
            Ok(())
        })
        .unwrap();

        assert_eq!(vault, target.canonicalize().unwrap());
        assert!(vault.join(".knowlet").is_dir());
    }

    #[test]
    fn rejects_existing_non_empty_directory_without_modifying_it() {
        let dir = tempdir().unwrap();
        let target = dir.path().join("B");
        fs::create_dir(&target).unwrap();
        fs::write(target.join("existing.md"), "# keep me").unwrap();

        let preview = super::preview_new_vault(dir.path(), "B");
        assert_eq!(
            preview.status,
            super::NewVaultPreviewStatus::ExistingNonEmpty
        );
        assert!(!preview.can_create);
        assert_eq!(preview.suggested_name.as_deref(), Some("B 2"));

        let err = super::create_vault_dir_with_initializer(dir.path(), "B", true, |target| {
            fs::create_dir_all(target.join(".knowlet")).unwrap();
            Ok(())
        })
        .unwrap_err();

        assert!(err.contains("contains files"));
        assert!(!target.join(".knowlet").exists());
        assert_eq!(
            fs::read_to_string(target.join("existing.md")).unwrap(),
            "# keep me"
        );
    }

    #[test]
    fn ignores_macos_metadata_when_deciding_empty_directory() {
        let dir = tempdir().unwrap();
        let target = dir.path().join("B");
        fs::create_dir(&target).unwrap();
        fs::write(target.join(".DS_Store"), "").unwrap();

        let vault = super::create_vault_dir_with_initializer(dir.path(), "B", true, |target| {
            fs::create_dir_all(target.join(".knowlet")).unwrap();
            Ok(())
        })
        .unwrap();

        assert_eq!(vault, target.canonicalize().unwrap());
        assert!(vault.join(".knowlet").is_dir());
    }

    #[test]
    fn rejects_new_vault_inside_existing_vault() {
        let dir = tempdir().unwrap();
        let outer = dir.path().join("outer");
        make_initialized_vault(&outer);

        let err = super::create_vault_dir_with_initializer(&outer, "nested", false, |_| Ok(()))
            .unwrap_err();

        assert!(err.contains("nested"));
        assert!(!outer.join("nested").exists());
    }

    #[test]
    fn delete_vault_local_files_uses_supplied_trash_remover() {
        let dir = tempdir().unwrap();
        let vault = dir.path().join("delete-me");
        fs::create_dir_all(vault.join(".knowlet")).unwrap();
        fs::write(vault.join("note.md"), "# keep recoverable").unwrap();
        let mut removed = Vec::new();

        super::delete_vault_local_files_with_remover(&vault, |path| {
            removed.push(path.to_path_buf());
            Ok(())
        })
        .unwrap();

        assert_eq!(removed, vec![vault.canonicalize().unwrap()]);
    }

    #[test]
    fn delete_vault_local_files_rejects_non_vault_folder() {
        let dir = tempdir().unwrap();
        let mut removed = false;

        let err = super::delete_vault_local_files_with_remover(dir.path(), |_| {
            removed = true;
            Ok(())
        })
        .unwrap_err();

        assert!(err.contains(".knowlet"));
        assert!(!removed);
    }

    #[test]
    fn rejects_frontend_dist_without_index() {
        let dir = tempdir().unwrap();

        let err = super::validate_frontend_dist(dir.path()).unwrap_err();

        assert!(err.contains("index.html"));
    }

    #[test]
    fn resolves_bundled_frontend_dist_before_dev_dist() {
        let dir = tempdir().unwrap();
        let macos_dir = dir.path().join("Contents").join("MacOS");
        let resources_dist = dir
            .path()
            .join("Contents")
            .join("Resources")
            .join("frontend-dist");
        let dev_dist = dir.path().join("dev-dist");
        fs::create_dir_all(&macos_dir).unwrap();
        fs::create_dir_all(&resources_dist).unwrap();
        fs::create_dir_all(&dev_dist).unwrap();
        fs::write(resources_dist.join("index.html"), "").unwrap();
        fs::write(dev_dist.join("index.html"), "").unwrap();
        let current_exe = macos_dir.join("knowlet-desktop");

        let dist = super::resolve_frontend_dist(&current_exe, &dev_dist).unwrap();

        assert_eq!(dist, resources_dist.canonicalize().unwrap());
    }

    #[test]
    fn resolves_dev_frontend_dist_when_bundle_resource_is_absent() {
        let dir = tempdir().unwrap();
        let macos_dir = dir.path().join("Contents").join("MacOS");
        let dev_dist = dir.path().join("dev-dist");
        fs::create_dir_all(&macos_dir).unwrap();
        fs::create_dir_all(&dev_dist).unwrap();
        fs::write(dev_dist.join("index.html"), "").unwrap();
        let current_exe = macos_dir.join("knowlet-desktop");

        let dist = super::resolve_frontend_dist(&current_exe, &dev_dist).unwrap();

        assert_eq!(dist, dev_dist.canonicalize().unwrap());
    }

    #[test]
    fn backend_program_prefers_override_binary() {
        let program = super::resolve_backend_program(
            Some("/tmp/knowlet-test-backend".into()),
            Path::new("/tmp/Knowlet.app/Contents/MacOS/knowlet-desktop"),
            Path::new("/repo"),
        )
        .unwrap();

        assert_eq!(program.executable, Path::new("/tmp/knowlet-test-backend"));
        assert!(program.prefix_args.is_empty());
    }

    #[test]
    fn agent_cli_env_points_at_the_bundled_sidecar() {
        let program = super::BackendProgram {
            executable: PathBuf::from("/Applications/Knowlet.app/Contents/MacOS/knowlet-backend"),
            prefix_args: Vec::new(),
        };
        let env = super::agent_cli_env(&program, Some(Path::new("/cfg/recent-vaults.json")));
        assert_eq!(
            env,
            vec![
                (
                    super::DESKTOP_CLI_PATH_ENV,
                    OsString::from("/Applications/Knowlet.app/Contents/MacOS/knowlet-backend"),
                ),
                (super::DESKTOP_RECENT_VAULTS_ENV, OsString::from("/cfg/recent-vaults.json")),
            ]
        );
    }

    #[test]
    fn agent_cli_env_has_no_cli_path_for_uv_run() {
        let program = super::BackendProgram {
            executable: PathBuf::from("uv"),
            prefix_args: vec!["run".into(), "knowlet".into()],
        };
        let env = super::agent_cli_env(&program, None);
        assert!(env.is_empty());
    }

    #[test]
    fn backend_program_prefers_bundled_sidecar() {
        let dir = tempdir().unwrap();
        let macos_dir = dir.path().join("Contents").join("MacOS");
        fs::create_dir_all(&macos_dir).unwrap();
        let sidecar = macos_dir.join("knowlet-backend");
        fs::write(&sidecar, "").unwrap();
        let current_exe = macos_dir.join("knowlet-desktop");

        let program =
            super::resolve_backend_program(None, &current_exe, Path::new("/repo")).unwrap();

        assert_eq!(program.executable, sidecar);
        assert!(program.prefix_args.is_empty());
    }

    #[test]
    fn backend_program_falls_back_to_uv_for_dev() {
        let program = super::resolve_backend_program(
            None,
            Path::new("/tmp/knowlet-desktop"),
            Path::new("/repo"),
        )
        .unwrap();

        assert_eq!(program.executable, Path::new("uv"));
        assert_eq!(
            program.prefix_args,
            vec!["run", "--directory", "/repo", "knowlet"]
        );
    }
}
