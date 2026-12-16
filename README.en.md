# Knowlet

> **English** | [中文](./README.md)

> **A personal knowledge base that organizes itself.**
> *会自己整理的个人知识库。*

Knowlet is an AI long-term memory layer + lower-burden PKM, built first for personal use and gradually opened to the public. AI takes over the low-ROI organization work — summarizing, classifying, sedimenting, retrieving — while you keep intent, thinking, and judgment. At the same time, any AI tool (Codex / Cursor / others) can actively retrieve from this knowledge base during a conversation — so the memory is visible not just inside knowlet, but across all your AI workflows.

> Knowlet's MVP is implemented (M0 end-to-end CLI / M1 user-context layer / M2 minimal web UI). It is in the "self-use first" phase; real-use feedback drives the roadmap. See [ADR-0007](./docs/decisions/0007-mvp-slice.en.md) and [`docs/design/mvp-slice.en.md`](./docs/design/mvp-slice.en.md).

## Quick start

```bash
# Install (requires Python 3.11+; optional [embed] extra pulls the local embedding model)
git clone https://github.com/FreeJolan/knowlet.git && cd knowlet
uv sync --extra embed                  # sync deps into project venv
uv tool install -e .                   # put `knowlet` on PATH (recommended; usable from any dir)

# Prepare a vault (any directory; iCloud / Syncthing / Dropbox work fine)
mkdir ~/my-vault && cd ~/my-vault
knowlet vault init .
knowlet config init       # wizard: OpenAI-compatible base_url / api_key / model
knowlet doctor            # smoke-test backend + LLM tool-call support
knowlet user edit         # (optional) write your own profile

# Use it
knowlet                   # no subcommand → drops into the chat REPL
knowlet web               # browser UI — http://127.0.0.1:8765
```

> **Don't want a global install?** Skip the `uv tool install` line and prefix commands with `uv run` from the source dir:
> ```bash
> cd /path/to/knowlet
> KNOWLET_VAULT=~/my-vault uv run knowlet web --port 8765
> KNOWLET_VAULT=~/my-vault uv run knowlet vault snapshot --label pre-upgrade
> ```
> Or `source .venv/bin/activate` once for bare `knowlet` commands in the current shell (`deactivate` to exit).
>
> **Upgrade** (all paths): `cd /path/to/knowlet && git pull && uv sync --extra embed && uv tool install -e . --force` (the trailing `uv tool install` only matters for that path).

The default LLM path is local `cliproxyapi` + Codex/GPT 5.5: `http://127.0.0.1:8317/v1` + `gpt-5.5`. The endpoint can still be any OpenAI-compatible service — OpenAI, OpenRouter, Ollama, or a community wrapper that exposes Codex / Cursor-style tools as an OpenAI endpoint. Knowlet probes the configured endpoint for capabilities (text, streaming, tool calling, Responses, hosted web search), so users do not have to manually declare the provider source. See [ADR-0005](./docs/decisions/0005-llm-integration-strategy.en.md) and [`docs/roadmap/ai-modes-roadmap.md`](./docs/roadmap/ai-modes-roadmap.md).

## Use it from Claude Code / Codex / Antigravity

External AI agents search, read and organize your knowledge base through the `knowlet` command; the app does not need to be open (see [ADR-0030](./docs/decisions/0030-external-agent-access.md)).

1. Desktop app: **Settings → Agents**, click "Install knowlet command", then install the Skill for the agents you use.
   From source: `knowlet agent install` installs the Skill; the command is already on your PATH.
2. Ask your agent: "search my knowlet for …", "save this summary to my knowlet inbox".

Ground rules:

- Agents write only when you ask. Notes they write are marked "Written by Claude Code" until you edit them yourself; every overwrite is backed up first.
- The `knowlet` command installed from the app uses the vault the app opened last; `knowlet vault current` tells you which. A CLI installed from source doesn't look for the app's vault: run it inside a vault or set `KNOWLET_VAULT`.
- Every data-layer command takes `--json`; the full reference is `knowlet agent skill reference.md`.

## Upgrade flow (data safety)

knowlet is still iterating fast (0.0.x). Before every `git pull`, **make a vault snapshot first** so you can roll back if anything goes sideways:

```bash
cd ~/my-vault
knowlet vault snapshot --label pre-upgrade   # full copy under .knowlet/snapshots/

cd ~/path/to/knowlet/source
git pull && uv sync --extra embed            # pull new code + sync deps

cd ~/my-vault
knowlet doctor                               # checks embedding / index / vault data integrity

# All clean → run for a while to confirm → delete the snapshot
ls .knowlet/snapshots/                       # or `knowlet vault list-snapshots`
rm -rf .knowlet/snapshots/<ts>-pre-upgrade

# Something broke → one-command rollback (also re-snapshots the broken state first, so you can undo the rollback if needed)
knowlet vault restore-snapshot pre-upgrade
knowlet reindex                              # rebuild FTS / vector index
```

**Guarantees**:

- Vault is a plain folder — you can `cp -R` / git commit / Syncthing back it up anytime
- Notes are Markdown + YAML frontmatter — any editor can read / repair
- Writes are atomic (`.tmp` → `rename`); a power cut won't leave half-files
- Delete is soft (`notes/.trash/`), recoverable via `knowlet notes restore <id>`
- Note frontmatter has `schema_version` (v1 default); future schema changes won't break old notes
- `knowlet doctor` walks every Note / Card / Draft / Task file and verifies they parse cleanly

## Core Principles

- **AI is an optional enhancement, not a requirement** — without AI, it's still a usable note library
- **Data sovereignty belongs to the user** — local-first, Markdown / JSON, you can pack up and leave anytime
- **Capability plugin-ization + AI compose, code execute** — code only exposes atomic capabilities; the LLM orchestrates workflows

See [ADR-0002 — Three Core Principles](./docs/decisions/0002-core-principles.en.md) and [ADR-0004 — AI Compose, Code Execute](./docs/decisions/0004-ai-compose-code-execute.en.md).

## Positioning: user owns, LLM proposes

> **Anything that lands in the vault goes through a review queue — the LLM never auto-commits.**

Knowlet's chat sediment, mining drafts, URL captures, and source ingests all flow through the same review queue: the LLM produces **candidates** (drafts, summaries, link suggestions, IA proposals), and the user approves before anything enters the vault. The LLM never auto-merges synonyms, auto-archives old notes, or rewrites existing content behind your back.

**Compared to "let the LLM run your wiki" patterns** (such as [Karpathy's LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f)), framed via Tiago Forte's CODE framework:

| Stage | "LLM runs your wiki" pattern | knowlet |
|---|---|---|
| Capture | user + AI scraping | user + AI scraping |
| **Organize** | **LLM auto-decides IA** | **User-owned**; AI proposes only on user-initiated trigger |
| **Distill** | **LLM auto-writes note bodies** | **AI produces candidates only → review queue → user approves** |
| Express | user (queries / generates slides) | user (writes notes / runs Quiz / sediments) |

Knowlet's essential differentiator is **no auto-Organize; Distill always flows through approval**. Across multi-year, multi-domain, multi-LLM-backend usage, **explainability and control matter more than maintenance savings**.

See [ADR-0013](./docs/decisions/0013-knowledge-management-contract.en.md) (the contract), [ADR-0023](./docs/decisions/0023-llm-wiki-comparison-and-takeaways.en.md) (the comparison and what we adopted), and [ADR-0024](./docs/decisions/0024-ai-assist-envelope.en.md) (the AI-assist envelope).

## Real Scenarios in Stage 1

See [ADR-0003](./docs/decisions/0003-wedge-pivot-ai-memory-layer.en.md):

- **A. Research / paper reading** — Discuss in embedded chat → AI draft → user reviews → save; later AI conversations auto-recall historical conclusions
- **B. Information stream subscription and organization** — Configure knowledge mining tasks → scheduled fetching + LLM organization → user reviews → save
- **C. Structured repeated memory + AI augmentation** — Foreign language vocabulary / domain concept distinction / writing assessment; SRS submodule + AI adjusts feedback by user context

The three scenarios share **one user context** (goals / preferences / mistake patterns / vocabulary mastery), and AI accumulates understanding across them.

## Document Index

- [`AGENTS.md`](./AGENTS.md) — **Collaboration guidelines for AI agents** (Codex / Cursor / others should read this first). Engineering discipline, the mandatory UI design workflow, roadmap reading order, no-wheel-reinvention principle, and more. `CLAUDE.md` remains only as a legacy-tool compatibility entrypoint.
- [`docs/`](./docs/) — Top-level entry to design documents
  - [`decisions/`](./docs/decisions/) — Architecture Decision Records (ADR)
  - [`design/`](./docs/design/) — Living docs: architecture / users / organization / tech stack / voice
  - [`roadmap/`](./docs/roadmap/) — Phase roadmap

## License

[MIT](./LICENSE)
