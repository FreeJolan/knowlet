"""`knowlet quiz` — scope-driven active recall (M7.4.0, ADR-0014).

CLI-only flow. The full UX (focus mode, scope picker, Cards reflux)
lands in M7.4.1+. This subcommand is the validation harness for the
generation + grading prompts: a developer / dogfooding user can run
`knowlet quiz <note-id>` and verify the quality of the generated
questions and the advisory grading before any UI exists.

Per ADR-0008, the CLI is the source of truth for the backend functions —
the web layer (M7.4.1) reuses `core/quiz.py` directly.
"""

from __future__ import annotations

from typing import Annotated

import typer
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Prompt

from knowlet.cli._common import (
    console,
    err_console,
    load_config_or_default,
    make_index,
    resolve_vault_or_die,
)
from knowlet.core.index import Index
from knowlet.core.llm import LLMClient
from knowlet.core.vault import Vault

app = typer.Typer(
    help="Active-recall quizzes over your notes (ADR-0014).",
    no_args_is_help=True,
)


def _resolve_note_id(vault: Vault, idx: Index, note_id_or_prefix: str) -> tuple[str, str, str]:
    """Resolve an 8-char-prefix or full ULID to (id, title, body). Raises
    typer.Exit on miss. Body is read from disk via `Note.from_file` so
    frontmatter is stripped and we always quiz against the latest text."""
    from knowlet.core.note import Note

    meta = idx.get_note_meta(note_id_or_prefix)
    if meta is None:
        rows = idx.list_notes(limit=None)
        matches = [r for r in rows if r["id"].startswith(note_id_or_prefix)]
        if len(matches) == 0:
            err_console.print(f"[red]no note matches[/red] {escape(repr(note_id_or_prefix))}")
            raise typer.Exit(code=2)
        if len(matches) > 1:
            err_console.print(
                f"[red]ambiguous prefix[/red] {escape(repr(note_id_or_prefix))} matches "
                f"{len(matches)} notes; pass a longer prefix"
            )
            raise typer.Exit(code=2)
        meta = matches[0]
    path = vault.resolve_note_path_from_index(meta["path"])
    if not path.exists():
        err_console.print(f"[red]note file missing on disk:[/red] {escape(str(path))}")
        raise typer.Exit(code=2)
    note = Note.from_file(path)
    return note.id, note.title, note.body


@app.command("run")
def quiz_run(
    note_ids: Annotated[
        list[str],
        typer.Argument(help="One or more Note ids (or 8-char prefixes) to quiz over."),
    ],
    n: Annotated[
        int,
        typer.Option("-n", "--num", help="Number of questions (default 5)."),
    ] = 5,
) -> None:
    """Run an active-recall quiz over the given Notes.

    Generates `n` questions via the configured LLM, asks each interactively,
    grades each answer, prints a summary. M7.4.0 — no persistence; once
    you exit, the session is gone. M7.4.1 wires the on-disk quiz store.
    """
    from datetime import UTC, datetime

    from knowlet.core.note import new_id
    from knowlet.core.quiz import (
        QuizSession,
        aggregate_score,
        generate_quiz,
        grade_answer,
    )

    if n < 1:
        err_console.print("[red]--num must be ≥ 1[/red]")
        raise typer.Exit(code=2)

    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    llm = LLMClient(cfg.llm)

    notes_for_llm: list[tuple[str, str, str]] = []
    note_titles: list[str] = []
    for nid in note_ids:
        rid, title, body = _resolve_note_id(vault, idx, nid)
        notes_for_llm.append((rid, title, body))
        note_titles.append(title)
    if not notes_for_llm:
        err_console.print("[red]no notes resolved[/red]")
        raise typer.Exit(code=2)

    console.print(
        f"[dim]Generating {n} questions over[/dim] "
        + ", ".join(f"[bold]《{escape(t)}》[/bold]" for t in note_titles)
        + "[dim]…[/dim]"
    )
    try:
        questions = generate_quiz(llm, notes_for_llm, n=n)
    except Exception as exc:
        err_console.print(f"[red]generation failed:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1) from None

    session = QuizSession(
        id=new_id(),
        started_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        model=cfg.llm.model,
        scope_type="notes",
        scope_note_ids=[r[0] for r in notes_for_llm],
        questions=questions,
    )

    for i, q in enumerate(questions, start=1):
        console.print()
        console.print(
            Panel(
                Markdown(q.question),
                title=f"[{i}/{len(questions)}] {escape(q.type)}",
                border_style="cyan",
            )
        )
        # Multiline-ish answer: a single line via Prompt is enough for
        # M7.4.0 dogfood. Real UI gets a textarea.
        answer = Prompt.ask("[bold]答[/bold] (Enter to skip)", default="")
        score, reason, missing = grade_answer(llm, q, answer)
        q.user_answer = answer
        q.ai_score = score
        q.grading_failed = score is None
        q.ai_reason = reason
        q.ai_missing = missing
        if score is None:
            console.print(f"[yellow]not graded[/yellow] · {reason}")
            console.print(f"[dim]reference:[/dim] {q.reference_answer}")
            continue
        color = "green" if score >= 4 else ("yellow" if score >= 3 else "red")
        console.print(f"[{color}]score: {score}/5[/{color}] · {escape(reason)}")
        if missing:
            console.print(
                "[dim]missing:[/dim] " + " · ".join(f"[dim]{escape(m)}[/dim]" for m in missing)
            )
        if score < 3:
            console.print(f"[dim]reference:[/dim] {escape(q.reference_answer)}")

    aggregate_score(session)
    console.print()
    console.print(
        Panel(
            f"[bold]session score: {session.session_score}/100[/bold]\n"
            f"correct: {session.n_correct}/{session.n_questions}  ·  "
            f"per-question avg: {session.session_score / 100 * 5:.1f}/5",
            title="Quiz summary",
            border_style="green",
        )
    )
