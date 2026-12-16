"""`knowlet mining` — knowledge-mining task commands."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

import typer
from rich.markup import escape
from rich.prompt import Confirm
from rich.table import Table

from knowlet.cli._common import (
    console,
    err_console,
    load_config_or_default,
    resolve_vault_or_die,
)
from knowlet.core.digest_items import AmbiguousIdError
from knowlet.core.drafts import AmbiguousDraftIdError
from knowlet.core.mining.runner import RunReport
from knowlet.core.mining.task_store import AmbiguousTaskIdError

app = typer.Typer(help="Knowledge-mining tasks (scenario B).", no_args_is_help=True)

# Raised by the task / digest-source / raw-info / draft stores when a short
# id prefix matches several entities. Each carries `.candidates`.
AMBIGUOUS_ID_ERRORS: tuple[type[LookupError], ...] = (
    AmbiguousTaskIdError,
    AmbiguousIdError,
    AmbiguousDraftIdError,
)


def print_ambiguous_id(exc: LookupError) -> None:
    given = (
        getattr(exc, "task_id", None)
        or getattr(exc, "given", None)
        or getattr(exc, "draft_id", None)
    )
    candidates = list(getattr(exc, "candidates", []))
    err_console.print(
        f"[red]ambiguous id {escape(repr(given))} matches {len(candidates)} items; "
        "pass a longer id:[/red]"
    )
    for candidate in candidates:
        err_console.print(f"  · {escape(str(candidate))}")


@contextmanager
def exit_on_ambiguous_id() -> Iterator[None]:
    """Report an id-prefix collision with its candidates and exit 2. The
    store refused to pick one, so nothing was changed."""
    try:
        yield
    except AMBIGUOUS_ID_ERRORS as exc:
        from knowlet.cli._output import EXIT_UNUSABLE, fail, json_mode

        if json_mode():
            fail(
                "ambiguous_id",
                str(exc),
                exit_code=EXIT_UNUSABLE,
                candidates=list(getattr(exc, "candidates", [])),
            )
        print_ambiguous_id(exc)
        raise typer.Exit(code=2) from exc


@app.command("list")
def mining_list() -> None:
    """List configured mining tasks."""
    from knowlet.core.mining.task_store import TaskStore

    vault = resolve_vault_or_die()
    store = TaskStore(vault.tasks_dir)
    tasks = store.list()
    if not tasks:
        console.print("[dim]no mining tasks yet — `knowlet mining add` to create one[/dim]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("id", style="dim", no_wrap=True)
    table.add_column("name")
    table.add_column("schedule")
    table.add_column("sources")
    table.add_column("on?", style="dim")
    for t in tasks:
        sched = (
            (t.schedule.every and f"every {t.schedule.every}")
            or (t.schedule.cron and f"cron {t.schedule.cron}")
            or "—"
        )
        srcs = ", ".join(s.url[:40] + ("…" if len(s.url) > 40 else "") for s in t.sources)
        table.add_row(
            t.id[:8] + "…",
            escape(t.name),
            escape(sched),
            escape(srcs),
            "yes" if t.enabled else "no",
        )
    console.print(table)


@app.command("add")
def mining_add(
    name: Annotated[str, typer.Option("--name", help="Human-readable task name.")],
    rss: Annotated[
        str | None,
        typer.Option("--rss", help="RSS / Atom feed URL (repeatable via comma)."),
    ] = None,
    url: Annotated[
        str | None,
        typer.Option("--url", help="Plain URL fetch (repeatable via comma)."),
    ] = None,
    every: Annotated[
        str | None,
        typer.Option(
            "--every",
            help="Interval: '30m' / '1h' / '6h' / '1d'. Use --cron for cron expressions.",
        ),
    ] = None,
    cron: Annotated[
        str | None,
        typer.Option("--cron", help="5-field cron expression (e.g. '0 9 * * *')."),
    ] = None,
    prompt: Annotated[
        str | None,
        typer.Option("--prompt", help="Extraction guidance for the LLM."),
    ] = None,
    output_language: Annotated[
        str | None,
        typer.Option(
            "--output-language",
            help="'en' | 'zh' | 'none' (skip translation). "
            "Default: inherit from cfg.general.language.",
        ),
    ] = None,
    max_items_per_run: Annotated[
        int,
        typer.Option(
            "--max-items-per-run",
            help="Hard ceiling on new items processed per run. Protects against an "
            "offline daemon waking up and chewing through a multi-day backlog in "
            "one LLM avalanche. Default 50; pass 0 to disable.",
        ),
    ] = 50,
    max_keep: Annotated[
        int,
        typer.Option(
            "--max-keep",
            help="Soft cap on the live drafts queue for this task. When new items "
            "push the count over the threshold, the oldest drafts are moved to "
            "drafts/.archive/ (recoverable). Default 30; pass 0 to disable.",
        ),
    ] = 30,
    critical_take: Annotated[
        bool,
        typer.Option(
            "--critical-take/--no-critical-take",
            help="M7.3.1: ask the LLM to add a `## Critical take` section with a "
            "content-grounded opinion on each draft (vs the default neutral "
            "summary). Off by default — adds tokens and not every feed warrants "
            "an opinion.",
        ),
    ] = False,
) -> None:
    """Create a new mining task."""
    from knowlet.core.mining.task import MiningTask, Schedule, SourceSpec
    from knowlet.core.mining.task_store import TaskStore

    if not (rss or url):
        err_console.print("[red]at least one --rss or --url is required[/red]")
        raise typer.Exit(code=2)
    if every and cron:
        err_console.print("[red]use --every OR --cron, not both[/red]")
        raise typer.Exit(code=2)

    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    store = TaskStore(vault.tasks_dir)

    sources: list[SourceSpec] = []
    if rss:
        sources.extend(SourceSpec(type="rss", url=u.strip()) for u in rss.split(",") if u.strip())
    if url:
        sources.extend(SourceSpec(type="url", url=u.strip()) for u in url.split(",") if u.strip())

    if output_language is None:
        resolved_lang = cfg.general.language
    elif output_language.lower() in ("none", "off", "source"):
        resolved_lang = None
    else:
        resolved_lang = output_language

    task = MiningTask(
        name=name,
        sources=sources,
        schedule=Schedule(every=every, cron=cron),
        prompt=prompt or "Summarize each item; surface anything new or surprising.",
        output_language=resolved_lang,
        max_items_per_run=None if max_items_per_run <= 0 else max_items_per_run,
        max_keep=None if max_keep <= 0 else max_keep,
        include_critical_take=critical_take,
    )
    problems = task.validate()
    if problems:
        err_console.print(f"[red]invalid task:[/red] {escape('; '.join(problems))}")
        raise typer.Exit(code=2)
    path = store.save(task)
    console.print(f"[green]created[/green] → {escape(str(path))}")


@app.command("edit")
def mining_edit(
    task_id: Annotated[str, typer.Argument(help="Task id (or 8-char prefix).")],
) -> None:
    """Open the task's Markdown file in $EDITOR for direct editing."""
    import subprocess

    from knowlet.core.editor import editor_command
    from knowlet.core.mining.task_store import TaskStore

    vault = resolve_vault_or_die()
    store = TaskStore(vault.tasks_dir)
    with exit_on_ambiguous_id():
        task = store.get(task_id)
    if task is None or task.path is None:
        err_console.print(f"[red]task not found:[/red] {escape(task_id)}")
        raise typer.Exit(code=1)
    try:
        subprocess.run(editor_command(task.path), check=True)  # noqa: S603 — the user's own $EDITOR
    except OSError as exc:
        err_console.print(
            f"[red]editor failed:[/red] {escape(str(exc))} — set $EDITOR to a working editor."
        )
        raise typer.Exit(code=2) from exc
    console.print(f"[green]edited[/green] → {escape(str(task.path))}")


@app.command("remove")
def mining_remove(
    task_id: Annotated[str, typer.Argument(help="Task id (or 8-char prefix).")],
) -> None:
    """Remove a mining task. The drafts it produced stay in <vault>/drafts/."""
    from knowlet.core.mining.task_store import TaskStore

    vault = resolve_vault_or_die()
    store = TaskStore(vault.tasks_dir)
    with exit_on_ambiguous_id():
        removed = store.delete(task_id)
    if not removed:
        err_console.print(f"[red]task not found:[/red] {escape(task_id)}")
        raise typer.Exit(code=1)
    console.print(f"[green]removed[/green] {escape(task_id)}")


@app.command("run")
def mining_run(
    task_id: Annotated[str, typer.Argument(help="Task id (or 8-char prefix).")],
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            "-n",
            help="Cap the number of new items processed this run (useful for quick verification).",
        ),
    ] = None,
) -> None:
    """Run a single mining task now."""
    _run_one_task(task_id, limit=limit)


@app.command("reset")
def mining_reset(
    task_id: Annotated[str, typer.Argument(help="Task id (or 8-char prefix).")],
    delete_drafts: Annotated[
        bool,
        typer.Option(
            "--delete-drafts",
            help="Also delete every draft this task previously produced. Without this flag, "
            "only the seen-set is cleared and existing drafts stay.",
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip the confirmation prompt for --delete-drafts."),
    ] = False,
) -> None:
    """Clear the seen-set so the next run re-extracts everything."""
    from knowlet.core.drafts import DraftStore
    from knowlet.core.mining.runner import reset_task_state
    from knowlet.core.mining.task_store import TaskStore

    vault = resolve_vault_or_die()
    store = TaskStore(vault.tasks_dir)
    with exit_on_ambiguous_id():
        task = store.get(task_id)
    if task is None:
        err_console.print(f"[red]task not found:[/red] {escape(task_id)}")
        raise typer.Exit(code=1)
    drafts = DraftStore(vault.drafts_dir)
    if delete_drafts and not yes:
        doomed = len(drafts.list_for_task(task.id))
        console.print(
            f"[bold red]permanently delete {doomed} draft(s)[/bold red] produced by "
            f"{escape(task.name)} ({task.id[:8]}…)"
        )
        if not Confirm.ask("delete them?", default=False):
            console.print("[dim]cancelled[/dim]")
            return
    out = reset_task_state(vault, task.id, drafts=drafts, delete_drafts=delete_drafts)
    console.print(
        f"[green]reset[/green] {escape(task.name)} ({task.id[:8]}…)  "
        f"seen_cleared={out['seen_cleared']}  drafts_deleted={out['drafts_deleted']}"
    )


@app.command("run-all")
def mining_run_all() -> None:
    """Run every enabled mining task now."""
    from knowlet.core.llm import LLMClient
    from knowlet.core.mining.runner import run_task
    from knowlet.core.mining.task_store import TaskStore

    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    if not cfg.llm.api_key:
        err_console.print("[red]LLM api_key is empty. Run `knowlet config init` first.[/red]")
        raise typer.Exit(code=2)
    store = TaskStore(vault.tasks_dir)
    tasks = [t for t in store.list() if t.enabled]
    if not tasks:
        console.print("[dim]no enabled tasks[/dim]")
        return
    llm = LLMClient(cfg.llm)
    for t in tasks:
        console.print(f"[bold]running[/bold] {escape(t.name)} ({t.id[:8]}…)")
        report = run_task(t, vault, llm, default_output_language=cfg.general.language)
        _render_run_report(report)


def _run_one_task(task_id: str, limit: int | None = None) -> None:
    from knowlet.core.llm import LLMClient
    from knowlet.core.mining.runner import run_task
    from knowlet.core.mining.task_store import TaskStore

    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    if not cfg.llm.api_key:
        err_console.print("[red]LLM api_key is empty. Run `knowlet config init` first.[/red]")
        raise typer.Exit(code=2)
    store = TaskStore(vault.tasks_dir)
    with exit_on_ambiguous_id():
        task = store.get(task_id)
    if task is None:
        err_console.print(f"[red]task not found:[/red] {escape(task_id)}")
        raise typer.Exit(code=1)
    llm = LLMClient(cfg.llm)
    console.print(f"[bold]running[/bold] {escape(task.name)} ({task.id[:8]}…)")
    report = run_task(
        task,
        vault,
        llm,
        default_output_language=cfg.general.language,
        max_items=limit,
    )
    _render_run_report(report)


def _render_run_report(report: RunReport) -> None:
    line = (
        f"  fetched={report.fetched}  new={report.new_items}  "
        f"drafts={report.drafts_created}  skipped_empty={report.skipped_empty}"
    )
    if getattr(report, "drafts_archived", 0):
        line += f"  archived={report.drafts_archived}"
    if report.errors:
        line += f"  errors={len(report.errors)}"
    console.print(line)
    for err in report.errors[:5]:
        console.print(f"  [red]· {escape(str(err))}[/red]")
    if len(report.errors) > 5:
        console.print(f"  [dim]…{len(report.errors) - 5} more errors[/dim]")
