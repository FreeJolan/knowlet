"""`knowlet digest` — information-intake source commands."""

from __future__ import annotations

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
from knowlet.cli.mining import _render_run_report, exit_on_ambiguous_id
from knowlet.core.digest import is_digest_task, list_digest_tasks
from knowlet.core.digest_items import RawInfoStore
from knowlet.core.digest_pull import pull_digest_sources
from knowlet.core.digest_review import (
    DigestReviewError,
    discard_pending_raw_infos,
    discard_raw_info,
)
from knowlet.core.digest_sources import DigestSource, DigestSourceStore
from knowlet.core.drafts import DraftStore
from knowlet.core.mining.task_store import TaskStore

app = typer.Typer(help="Information digest sources and intake runs.", no_args_is_help=True)


def _source_store() -> DigestSourceStore:
    vault = resolve_vault_or_die()
    return DigestSourceStore(vault.digest_sources_dir)


@app.command("list")
def digest_list() -> None:
    """List configured digest sources."""
    sources = _source_store().list()
    if not sources:
        console.print("[dim]no digest sources yet — `knowlet digest add` to create one[/dim]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("id", style="dim", no_wrap=True)
    table.add_column("name")
    table.add_column("kind")
    table.add_column("source")
    table.add_column("on?", style="dim")
    table.add_column("pull", style="dim")
    table.add_column("last error")
    for source in sources:
        value = source.url if source.kind == "rss" else source.prompt
        value = (value or "").replace("\n", " ")
        preview = value[:48] + ("…" if len(value) > 48 else "")
        table.add_row(
            source.id[:8] + "…",
            escape(source.name),
            source.kind,
            escape(preview),
            "yes" if source.enabled else "no",
            source.pull_status,
            escape(source.last_error or "—"),
        )
    console.print(table)


@app.command("add")
def digest_add(
    name: Annotated[str, typer.Option("--name", help="Human-readable source name.")],
    rss: Annotated[
        str | None,
        typer.Option("--rss", help="RSS / Atom feed URL."),
    ] = None,
    prompt: Annotated[
        str | None,
        typer.Option("--prompt", help="Prompt Source instruction."),
    ] = None,
    enabled: Annotated[
        bool,
        typer.Option("--enabled/--disabled", help="Whether the scheduler should run it."),
    ] = True,
) -> None:
    """Create an RSS Source or Prompt Source for the Stage C v2 inbox."""
    if bool(rss) == bool(prompt):
        err_console.print("[red]use exactly one of --rss or --prompt[/red]")
        raise typer.Exit(code=2)

    vault = resolve_vault_or_die()
    if rss:
        source = DigestSource(name=name, kind="rss", url=rss.strip(), enabled=enabled)
    else:
        source = DigestSource(
            name=name,
            kind="prompt",
            prompt=(prompt or "").strip(),
            enabled=enabled,
        )

    problems = source.validate()
    if problems:
        err_console.print(f"[red]invalid digest source:[/red] {escape('; '.join(problems))}")
        raise typer.Exit(code=2)
    path = DigestSourceStore(vault.digest_sources_dir).save(source)
    console.print(f"[green]created digest source[/green] → {escape(str(path))}")


def _set_enabled(source_id: str, enabled: bool) -> None:
    store = _source_store()
    with exit_on_ambiguous_id():
        source = store.get(source_id)
    if source is None:
        err_console.print(f"[red]digest source not found:[/red] {escape(source_id)}")
        raise typer.Exit(code=1)
    source.enabled = enabled
    store.save(source)
    console.print(f"[green]{'enabled' if enabled else 'disabled'}[/green] {source.id[:8]}…")


@app.command("enable")
def digest_enable(
    source_id: Annotated[str, typer.Argument(help="Digest source id.")],
) -> None:
    """Enable a digest source."""
    _set_enabled(source_id, True)


@app.command("disable")
def digest_disable(
    source_id: Annotated[str, typer.Argument(help="Digest source id.")],
) -> None:
    """Disable a digest source."""
    _set_enabled(source_id, False)


@app.command("remove")
def digest_remove(
    source_id: Annotated[str, typer.Argument(help="Digest source id.")],
) -> None:
    """Remove a digest source."""
    vault = resolve_vault_or_die()
    source_store = DigestSourceStore(vault.digest_sources_dir)
    with exit_on_ambiguous_id():
        removed = source_store.delete(source_id)
    if removed:
        console.print(f"[green]removed[/green] {escape(source_id)}")
        return

    # Back-compat for Stage C v1 digest tasks created before source v2.
    store = TaskStore(vault.tasks_dir)
    with exit_on_ambiguous_id():
        task = store.get(source_id)
    if task is None or not is_digest_task(task):
        err_console.print(f"[red]digest source not found:[/red] {escape(source_id)}")
        raise typer.Exit(code=1)
    store.delete(task.id)
    console.print(f"[green]removed[/green] {escape(source_id)}")


@app.command("run")
def digest_run(
    source_id: Annotated[
        str | None,
        typer.Argument(help="Optional digest source id. Omit to run all enabled sources."),
    ] = None,
    limit: Annotated[
        int | None,
        typer.Option(
            "--limit",
            "-n",
            help="Cap the number of new items processed this run.",
        ),
    ] = None,
) -> None:
    """Run one digest source, or every enabled digest source, now."""
    from knowlet.core.llm import LLMClient
    from knowlet.core.mining.runner import run_task

    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    if not cfg.llm.api_key:
        err_console.print("[red]LLM api_key is empty. Run `knowlet config init` first.[/red]")
        raise typer.Exit(code=2)
    source_store = DigestSourceStore(vault.digest_sources_dir)
    if source_id:
        with exit_on_ambiguous_id():
            source = source_store.get(source_id)
        if source is not None:
            report = pull_digest_sources(
                vault=vault,
                llm=LLMClient(cfg.llm),
                source_ids=[source.id],
                max_items=limit,
            )
            console.print(
                "[green]digest pull[/green] "
                f"fetched={report.fetched} new={report.new_items} "
                f"created={report.created} skipped={report.skipped}"
            )
            if report.paused:
                console.print("[yellow]paused[/yellow] pending raw info limit reached")
            _exit_on_pull_errors(report.errors)
            return
    else:
        sources = [source for source in source_store.list() if source.enabled]
        if sources:
            report = pull_digest_sources(
                vault=vault,
                llm=LLMClient(cfg.llm),
                max_items=limit,
            )
            pending = RawInfoStore(vault.digest_items_dir).pending_count()
            console.print(
                "[green]digest pull[/green] "
                f"sources={len(report.source_ids)} fetched={report.fetched} "
                f"new={report.new_items} created={report.created} "
                f"skipped={report.skipped} pending={pending}"
            )
            if report.paused:
                console.print("[yellow]paused[/yellow] pending raw info limit reached")
            _exit_on_pull_errors(report.errors)
            return

    store = TaskStore(vault.tasks_dir)
    if source_id:
        with exit_on_ambiguous_id():
            task = store.get(source_id)
        tasks = [task] if task is not None and is_digest_task(task) else []
    else:
        tasks = [task for task in list_digest_tasks(store) if task.enabled]
    if not tasks:
        if source_id:
            # An id the user typed that matches nothing is an error for
            # scripts, not an empty run.
            err_console.print(f"[red]digest source not found:[/red] {escape(source_id)}")
            raise typer.Exit(code=1)
        console.print("[dim]no matching digest sources[/dim]")
        return
    llm = LLMClient(cfg.llm)
    failed = False
    for task in tasks:
        console.print(f"[bold]running[/bold] {escape(task.name)} ({task.id[:8]}…)")
        task_report = run_task(
            task,
            vault,
            llm,
            default_output_language=cfg.general.language,
            max_items=limit,
        )
        _render_run_report(task_report)
        failed = failed or bool(task_report.errors)
    if failed:
        raise typer.Exit(code=1)


def _exit_on_pull_errors(errors: list[str]) -> None:
    """Print pull errors and exit 1 if there were any, so cron jobs and
    scripts see a failed run (every source failing used to exit 0)."""
    for error in errors:
        err_console.print(f"[red]{escape(error)}[/red]")
    if errors:
        raise typer.Exit(code=1)


@app.command("discard")
def digest_discard(
    info_id: Annotated[str, typer.Argument(help="Raw Info item id.")],
) -> None:
    """Discard one Raw Info item and archive its linked note Draft if present."""
    vault = resolve_vault_or_die()
    try:
        result = discard_raw_info(
            items=RawInfoStore(vault.digest_items_dir),
            drafts=DraftStore(vault.drafts_dir),
            info_id=info_id,
        )
    except KeyError:
        err_console.print(f"[red]raw info not found:[/red] {escape(info_id)}")
        raise typer.Exit(code=1) from None
    except DigestReviewError as exc:
        err_console.print(f"[red]cannot discard raw info:[/red] {escape(str(exc))}")
        raise typer.Exit(code=2) from None
    suffix = (
        f" and archived draft {result.deleted_draft_id[:8]}…"
        if result.deleted_draft_id and result.draft_deleted
        else ""
    )
    console.print(f"[green]discarded[/green] {result.item.id[:8]}…{suffix}")


@app.command("clear")
def digest_clear(
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip the confirmation prompt."),
    ] = False,
) -> None:
    """Discard every pending Raw Info item in the digest queue.

    Discarded items are not fetched again by later pulls, and their linked
    drafts move to `drafts/.archive/`."""
    vault = resolve_vault_or_die()
    items = RawInfoStore(vault.digest_items_dir)
    if not yes:
        pending = items.pending_count()
        if pending == 0:
            console.print("[dim]no pending raw info items[/dim]")
            return
        console.print(
            f"[bold yellow]about to discard {pending} pending raw info item(s)[/bold yellow] "
            "(they will not be pulled again; linked drafts move to drafts/.archive/)"
        )
        if not Confirm.ask("discard them all?", default=False):
            console.print("[dim]cancelled[/dim]")
            return
    result = discard_pending_raw_infos(
        items=items,
        drafts=DraftStore(vault.drafts_dir),
    )
    console.print(f"[green]discarded[/green] {result.discarded_count} pending raw info item(s)")
    if result.deleted_draft_ids:
        console.print(
            "[dim]archived linked drafts:[/dim] "
            + ", ".join(draft_id[:8] + "…" for draft_id in result.deleted_draft_ids)
        )
