---
name: knowlet
description: Read and write the user's personal knowledge base (Knowlet) through the `knowlet` CLI. Use when the user mentions Knowlet, "my notes", "my knowledge base" or 我的笔记 / 知识库, asks what they wrote or know about something, or asks to save, record, append to, organize, tag or move notes, save a draft for later review, make flashcards, or check their user profile.
---

# Knowlet

Knowlet is the user's local, Markdown-based knowledge base. The `knowlet` CLI reads and writes it directly; the Knowlet app does not need to be running. When it is running, it picks up your changes within a few seconds.

Always pass `--json`. Success prints one JSON document on stdout. Failure prints `{"error": {"code", "message", "hint"}}` on stderr and exits non-zero (1 = the operation failed, 2 = ambiguous id or no vault). Ids in JSON are complete; use them as given.

## Before the first command

```bash
knowlet vault current --json
```

Tell the user which vault you are using (`path`). If the command is not found, ask the user to open Knowlet → Settings → Agents and click "Install knowlet command". If it reports `vault_not_found`, ask them to open their vault in the app once.

## Finding and reading

```bash
knowlet search "query in any language" --json      # → [{id, title, folder, snippet, score}]
knowlet notes show <id> --json                       # → {id, title, folder, tags, body, updated_at, origin, …}
knowlet ls --json --recent -n 20                     # newest notes; --folder <path>, --all
knowlet notes folders --json                         # → [{path, note_count}]
knowlet tags list --json / knowlet tags show <tag> --json
knowlet notes backlinks <id> --json                  # notes that link here via [[Title]]
```

Search before answering anything the user may have written about, and before creating a note on a topic that may already exist: prefer appending to an existing note over creating a near-duplicate. Cite the note titles you used. Search `score` only ranks hits within one query; do not compare it across queries or read it as relevance.

## Writing — only when the user asks

Write only when the user explicitly asks you to save, record, change or organize something. When they asked, write directly and then report what you wrote (title, folder, id); when you only think something is worth saving, ask first. Never write on your own initiative.

Always pass `--agent <your-name>` (for example `claude-code`, `codex`, `antigravity`) on `notes new`, `notes update` and `drafts commit`. Knowlet marks the note as agent-written so the user can review it; the mark disappears once they edit the note themselves.

```bash
# new note (body from stdin). --folder is a path under the vault's notes
# root and is created if missing; --tag repeats.
knowlet notes new --title "Title" --folder "inbox" --tag topic --tag other --agent claude-code --json --body-file - <<'EOF'
Markdown body. Don't repeat the title as a heading: it is stored separately.
Inline #tags are added to the note's tags.
Link other notes with [[Their Title]]; the link resolves once a note with that title exists.
EOF

# add to an existing note without rewriting it
knowlet notes update <id> --append-file - --agent claude-code --json <<'EOF'
New paragraph.
EOF

# replace the body: read it first, then guard against concurrent edits
knowlet notes show <id> --json            # note its updated_at
knowlet notes update <id> --body-file - --base-updated-at <updated_at> --agent claude-code --json <<'EOF'
Full new body.
EOF
```

If an update fails with `conflict`, the user changed the note meanwhile: read it again and redo your edit on the new text. Every overwrite is backed up automatically.

When the user wants to look at something before it becomes a note, save it as a draft instead; they review drafts in the app:

```bash
knowlet drafts new --title "Title" --json --body-file - <<'EOF'
…
EOF
```

## Organizing

```bash
knowlet notes mv <id> <folder> --json
knowlet notes mkdir <folder> --json
knowlet notes rnfolder <folder> <new-name> --json
knowlet notes update <id> --add-tag t --remove-tag old --json
knowlet notes delete <id> --yes --json      # to the trash; `knowlet notes restore <trash-name> --json` undoes it
```

Deleting needs `--yes`. Only delete what the user named. Never run `notes purge`, `vault restore-snapshot`, `vault import`, `backups restore` or `sync` commands unless the user explicitly asks for that exact operation.

## More

Drafts, flashcards, the user profile and every option with its JSON shape: see [reference.md](reference.md).
