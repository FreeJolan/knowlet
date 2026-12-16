# knowlet CLI reference (for agents)

All commands below accept `--json`. `<id>` accepts a full id or a unique prefix; an ambiguous prefix fails with `ambiguous_id` (exit 2) and lists `candidates`.

## Errors

stderr: `{"error": {"code": "...", "message": "...", "hint": "..."}}`

| code | meaning | exit |
|---|---|---|
| `vault_not_found` | no vault: open one in the app, or set `KNOWLET_VAULT` | 2 |
| `not_found` | no such note / folder / draft / card | 1 |
| `ambiguous_id` | id prefix matches several; see `candidates` | 2 |
| `invalid_input` | bad argument (empty title, folder outside the vault, …) | 1 |
| `conflict` | `--base-updated-at` no longer matches; re-read and retry | 1 |
| `corrupted_frontmatter` | the note's properties can't be read; ask the user to repair it in the app | 1 |
| `confirmation_required` | destructive command without `--yes` | 1 |
| `config_error` / `index_mismatch` | the vault needs the user's attention; show them `hint` | 2 |
| `internal` | a knowlet bug; tell the user | 1 |

## Vault

- `knowlet vault current` → `{path, name, source}`; `source` is `env` (`KNOWLET_VAULT`), `cwd` (run inside a vault) or `desktop` (last vault opened in the app; only through the `knowlet` command the app installs).

## Notes

Note object: `{id, title, folder, path, tags, aliases, kind, status, source, created_at, updated_at, origin, frontmatter_status, body}`. `kind` is `knowledge` (the user's own understanding) or `reference` (material kept for lookup). `origin` is `null` or `{kind: "ai-drafted" | "ai-revised", agent}`.

Note summary (lists): `{id, title, folder, tags, created_at, updated_at}`.

- `knowlet search <query> [-n 10]` → `[{id, title, folder, snippet, score}]`. Keyword + semantic; templates excluded.
- `knowlet ls [--recent] [-n 20 | --all] [--folder <path>]` → `[summary]`. `--folder ''` = top level only; a folder lists only notes directly in it.
- `knowlet notes show <id>` → note.
- `knowlet notes new --title T [--body TEXT | --body-file F|-] [--folder F] [--tag X]… [--kind knowledge|reference] [--template ID] [--source URL] [--agent NAME]` → note. The folder is created if missing.
- `knowlet notes update <id> [--title T] [--body TEXT | --body-file F|- | --append TEXT | --append-file F|-] [--tag X]… [--add-tag X]… [--remove-tag X]… [--base-updated-at TS] [--allow-empty] [--agent NAME]` → note. `--tag` replaces all tags. An empty new body is refused unless `--allow-empty`.
- `knowlet notes folders` → `[{path, note_count}]` (`note_count` = notes directly inside).
- `knowlet notes backlinks <id>` → `[{source_id, source_title, line, sentence}]`.
- `knowlet notes mv <id> <folder>` (`.` = top level) → `{id, folder, path}`.
- `knowlet notes mkdir <folder>` → `{path}`.
- `knowlet notes rnfolder <folder> <new-name>` / `knowlet notes mvfolder <folder> <new-parent>` → `{path, moved_note_ids}`.
- `knowlet notes rmfolder <folder> --yes` → `{path, trashed_note_ids}` (notes go to the trash).
- `knowlet notes delete <id> --yes` → `{id, title, trash_name}`.
- `knowlet notes trash` → `[{name, id, title, trashed_from, size, trashed_at}]`, newest first.
- `knowlet notes restore <trash-name | id prefix>` → note (re-indexed).
- `knowlet tags list` → `[{tag, count}]`; `knowlet tags show <tag>` → `[summary]`.
- `knowlet graph export` → `{nodes, edges}` of `[[Title]]` links.

## Drafts

Draft object: `{id, title, kind, tags, source, folder, task_id, created_at, updated_at, age_days, has_pending_diff}` (+ `body`, `pending_diff_body` from `show` / `new`).

- `knowlet drafts new --title T [--body … | --body-file …] [--tag X]… [--kind …] [--folder F] [--source URL]` → draft.
- `knowlet drafts list` → `[draft]`; `knowlet drafts show <id>` → draft with body.
- `knowlet drafts commit <id> [--agent NAME]` → `{draft_id, note_id, title, path}`. Only when the user asks to turn a draft into a note.
- `knowlet drafts reject <id>` → `{id, archived_to}` (recoverable from `drafts/.archive/`).

## Flashcards

Card object: `{id, type, front, back, tags, due}`.

- `knowlet cards new --front Q --back A [--tags a,b] [--type basic|cloze]` → card (due now).
- `knowlet cards due [-n 20]` → `[card]`.
- `knowlet cards show <id>` → card.
- `knowlet cards rate <id> again|hard|good|easy` → card with its next `due`.

## User profile

- `knowlet user show` → `{exists, path, name, body, created_at, updated_at}`. The user's own description of themselves; read it to tailor answers.
- `knowlet user set --body-file -` → same; the previous version is backed up. Only when the user asks you to change it.
