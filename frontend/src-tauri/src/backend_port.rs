//! The main window loads the backend at http://127.0.0.1:<port>, so the port
//! is part of the page's origin, and WebKit keys localStorage by origin:
//! theme, open tabs, Discuss history and unsaved editor text. Each install
//! keeps one preferred port so those survive restarts.

use std::fs;
use std::path::Path;

use serde::{Deserialize, Serialize};

const BACKEND_PORT_VERSION: u8 = 1;

#[derive(Serialize, Deserialize)]
struct BackendPortFile {
    version: u8,
    port: u16,
}

pub fn load_preferred_port(path: &Path) -> Option<u16> {
    let content = fs::read_to_string(path).ok()?;
    let file: BackendPortFile = serde_json::from_str(&content).ok()?;
    (file.port != 0).then_some(file.port)
}

pub fn save_preferred_port(path: &Path, port: u16) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|err| format!("failed to create desktop config directory: {err}"))?;
    }
    let content = serde_json::to_string_pretty(&BackendPortFile {
        version: BACKEND_PORT_VERSION,
        port,
    })
    .map_err(|err| format!("failed to serialize backend port: {err}"))?;
    let tmp_path = path.with_extension("json.tmp");
    fs::write(&tmp_path, content).map_err(|err| format!("failed to write backend port: {err}"))?;
    fs::rename(&tmp_path, path).map_err(|err| format!("failed to replace backend port: {err}"))
}

/// Whether a backend that started on `used` should become the preferred
/// port. Yes on first launch and when another program holds the preferred
/// port (or every launch would get a fresh origin again); no when the
/// preferred port was only busy because our own previous backend still holds
/// it — a vault switch starts the new backend before stopping the old one,
/// and the user's data lives under the preferred port's origin.
pub fn should_persist_port(
    preferred: Option<u16>,
    used: u16,
    held_by_previous_backend: Option<u16>,
) -> bool {
    match preferred {
        None => true,
        Some(port) if port == used => false,
        Some(port) => held_by_previous_backend != Some(port),
    }
}

#[cfg(test)]
mod tests {
    use std::fs;

    use tempfile::tempdir;

    #[test]
    fn preferred_port_round_trips_through_the_config_file() {
        let dir = tempdir().unwrap();
        let store = dir.path().join("config").join("backend-port.json");

        assert_eq!(super::load_preferred_port(&store), None);
        super::save_preferred_port(&store, 51234).unwrap();
        assert_eq!(super::load_preferred_port(&store), Some(51234));
        super::save_preferred_port(&store, 51235).unwrap();
        assert_eq!(super::load_preferred_port(&store), Some(51235));
    }

    #[test]
    fn unreadable_port_file_means_no_preference() {
        let dir = tempdir().unwrap();
        let store = dir.path().join("backend-port.json");

        fs::write(&store, "not json").unwrap();
        assert_eq!(super::load_preferred_port(&store), None);
        fs::write(&store, r#"{"version":1,"port":0}"#).unwrap();
        assert_eq!(super::load_preferred_port(&store), None);
    }

    #[test]
    fn first_launch_and_foreign_conflicts_move_the_preferred_port() {
        // No preference yet: whatever port the first backend got becomes it.
        assert!(super::should_persist_port(None, 50000, None));
        // Preferred port taken by some other program: move for good, or
        // every launch would land on a fresh origin again.
        assert!(super::should_persist_port(Some(50000), 50001, None));
        assert!(super::should_persist_port(Some(50000), 50001, Some(49000)));
    }

    #[test]
    fn preferred_port_stays_when_used_or_only_held_by_our_previous_backend() {
        assert!(!super::should_persist_port(Some(50000), 50000, None));
        // A vault switch starts the new backend while the previous one still
        // holds the preferred port; it frees up again once that one stops.
        assert!(!super::should_persist_port(Some(50000), 50001, Some(50000)));
    }
}
