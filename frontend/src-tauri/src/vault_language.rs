//! UI language for the vault launcher. The main window asks its backend
//! (`/api/health` reports the vault's `[general] language`); the launcher has
//! no backend, so the shell reads the same setting from the vault the app
//! would reopen.

use std::fs;
use std::path::Path;

use crate::backend::VAULT_MARKER_DIR;
use crate::recent_vaults::load_valid_recent_vaults;

const CONFIG_FILENAME: &str = "config.toml";
/// What knowlet.config.load_config reads when config.toml is missing (a vault
/// restored from Drive before its first backend start).
const SYNCED_CONFIG_SNAPSHOT: [&str; 2] = ["sync", "config-public.toml"];

/// `[general] language` of the most recent vault that can be opened, or
/// `None` when there is no such vault or it does not set one.
pub fn recent_vault_ui_language(recent_vaults_path: &Path) -> Option<String> {
    let vault = load_valid_recent_vaults(recent_vaults_path)
        .into_iter()
        .next()?;
    vault_ui_language(&vault)
}

/// `[general] language` from the vault's config, picked the way the backend
/// picks it. `None` when the file is missing, unreadable or not valid TOML,
/// or does not set a language; the caller falls back to the system language.
pub fn vault_ui_language(vault: &Path) -> Option<String> {
    let marker = vault.join(VAULT_MARKER_DIR);
    let config = marker.join(CONFIG_FILENAME);
    let path = if config.exists() {
        config
    } else {
        SYNCED_CONFIG_SNAPSHOT
            .iter()
            .fold(marker, |dir, part| dir.join(part))
    };
    let table: toml::Table = fs::read_to_string(path).ok()?.parse().ok()?;
    let language = table.get("general")?.get("language")?.as_str()?.trim();
    (!language.is_empty()).then(|| language.to_string())
}

#[cfg(test)]
mod tests {
    use std::fs;
    use std::path::{Path, PathBuf};

    use tempfile::tempdir;

    use crate::recent_vaults::save_recent_vaults;

    fn make_vault(root: &Path, name: &str, config: Option<&str>) -> PathBuf {
        let vault = root.join(name);
        fs::create_dir_all(vault.join(".knowlet")).unwrap();
        if let Some(config) = config {
            fs::write(vault.join(".knowlet").join("config.toml"), config).unwrap();
        }
        vault.canonicalize().unwrap()
    }

    #[test]
    fn reads_language_the_backend_writes() {
        // Shape of knowlet.config.save_config output.
        let dir = tempdir().unwrap();
        let vault = make_vault(
            dir.path(),
            "notes",
            Some(
                "[general]\nlanguage = \"zh\"\n\n[llm]\nmodel = \"gpt\"\napi_key = \"stub\"\n\n\
                 [embedding]\nbackend = \"dummy\"\ndim = 32\n",
            ),
        );

        assert_eq!(super::vault_ui_language(&vault).as_deref(), Some("zh"));
    }

    #[test]
    fn reads_hand_edited_toml_forms() {
        let dir = tempdir().unwrap();
        for (name, config) in [
            ("literal", "# mine\n[general] # ui\nlanguage = 'zh'  # 中文\n"),
            ("dotted", "general.language = \"zh\"\n"),
            ("inline", "general = { language = \"zh\" }\n"),
            ("later-table", "[llm]\nlanguage = \"en\"\n\n[general]\nlanguage = \"zh\"\n"),
        ] {
            let vault = make_vault(dir.path(), name, Some(config));
            assert_eq!(
                super::vault_ui_language(&vault).as_deref(),
                Some("zh"),
                "{name}: {config:?}"
            );
        }
    }

    #[test]
    fn unknown_when_config_does_not_say() {
        let dir = tempdir().unwrap();
        for (name, config) in [
            ("no-config", None),
            ("no-general", Some("[llm]\nlanguage = \"zh\"\n")),
            ("no-language", Some("[general]\n")),
            ("not-a-string", Some("[general]\nlanguage = 3\n")),
            ("blank", Some("[general]\nlanguage = \"  \"\n")),
            // The backend itself refuses to start on this file; the launcher
            // must still open.
            ("malformed", Some("[general\nlanguage = \"zh\"\n")),
        ] {
            let vault = make_vault(dir.path(), name, config);
            assert_eq!(super::vault_ui_language(&vault), None, "{name}: {config:?}");
        }
    }

    #[test]
    fn falls_back_to_synced_config_snapshot_like_the_backend() {
        // knowlet.config.load_config reads the synced snapshot when a
        // restored vault has no config.toml yet.
        let dir = tempdir().unwrap();
        let vault = make_vault(dir.path(), "restored", None);
        let sync_dir = vault.join(".knowlet").join("sync");
        fs::create_dir_all(&sync_dir).unwrap();
        fs::write(
            sync_dir.join("config-public.toml"),
            "[general]\nlanguage = \"zh\"\n",
        )
        .unwrap();

        assert_eq!(super::vault_ui_language(&vault).as_deref(), Some("zh"));

        fs::write(
            vault.join(".knowlet").join("config.toml"),
            "[general]\nlanguage = \"en\"\n",
        )
        .unwrap();
        assert_eq!(super::vault_ui_language(&vault).as_deref(), Some("en"));
    }

    #[test]
    fn uses_the_most_recent_vault_that_can_be_opened() {
        let dir = tempdir().unwrap();
        let store = dir.path().join("recent-vaults.json");
        let gone = dir.path().join("gone");
        let zh = make_vault(dir.path(), "zh", Some("[general]\nlanguage = \"zh\"\n"));
        let en = make_vault(dir.path(), "en", Some("[general]\nlanguage = \"en\"\n"));

        save_recent_vaults(&store, &[gone, zh, en]).unwrap();
        assert_eq!(
            super::recent_vault_ui_language(&store).as_deref(),
            Some("zh")
        );
    }

    #[test]
    fn unknown_without_recent_vaults() {
        let dir = tempdir().unwrap();
        let store = dir.path().join("recent-vaults.json");

        assert_eq!(super::recent_vault_ui_language(&store), None);
        save_recent_vaults(&store, &[]).unwrap();
        assert_eq!(super::recent_vault_ui_language(&store), None);
    }

    #[test]
    fn most_recent_vault_without_a_language_is_unknown() {
        // Not the next vault's language: the launcher reopens this one.
        let dir = tempdir().unwrap();
        let store = dir.path().join("recent-vaults.json");
        let unset = make_vault(dir.path(), "unset", None);
        let zh = make_vault(dir.path(), "zh", Some("[general]\nlanguage = \"zh\"\n"));

        save_recent_vaults(&store, &[unset, zh]).unwrap();
        assert_eq!(super::recent_vault_ui_language(&store), None);
    }
}
