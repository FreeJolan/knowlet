"""`knowlet user` — user profile show / edit / set."""

from __future__ import annotations

from typing import Annotated, Any

import typer
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel

from knowlet.cli._common import console, err_console, resolve_vault_or_die
from knowlet.cli._output import JsonOpt, emit, fail, set_json_mode
from knowlet.cli._serialize import read_text_arg
from knowlet.core.user_profile import UserProfile

app = typer.Typer(
    help="User profile (`<vault>/users/me.md`).",
    no_args_is_help=True,
)


def _profile_json(profile: UserProfile | None, path: str) -> dict[str, Any]:
    if profile is None:
        return {"exists": False, "path": path}
    return {
        "exists": True,
        "path": path,
        "name": profile.name,
        "body": profile.body,
        "created_at": profile.created_at,
        "updated_at": profile.updated_at,
    }


@app.command("show")
def user_show(as_json: JsonOpt = False) -> None:
    """Print the user profile (or note that none exists yet)."""
    from knowlet.core.user_profile import read_profile

    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    profile = read_profile(vault.profile_path)
    if as_json:
        emit(_profile_json(profile, str(vault.profile_path)))
        return
    if profile is None:
        console.print("[dim]no profile yet — `knowlet user edit` to create one.[/dim]")
        return
    console.print(Panel(Markdown(profile.body), title=escape(str(vault.profile_path))))
    console.print(f"[dim]updated_at: {profile.updated_at}[/dim]")


@app.command("set")
def user_set(
    body: Annotated[str | None, typer.Option("--body", help="New profile text.")] = None,
    body_file: Annotated[
        str | None,
        typer.Option("--body-file", help="Read the profile from a file ('-' = stdin)."),
    ] = None,
    allow_empty: Annotated[
        bool, typer.Option("--allow-empty", help="Allow clearing the profile.")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Replace the profile text without opening an editor. The previous
    version is backed up first."""
    from knowlet.core.user_profile import read_profile, write_profile

    set_json_mode(as_json)
    text = read_text_arg(body, body_file, what="body")
    if text is None:
        fail("invalid_input", "pass --body or --body-file")
    if not text.strip() and not allow_empty:
        fail(
            "invalid_input",
            "the new profile is empty; nothing was changed",
            hint="pass --allow-empty to clear it on purpose",
        )
    vault = resolve_vault_or_die()
    existing = read_profile(vault.profile_path)
    profile = UserProfile(body=text, name=existing.name if existing else None)
    if existing is not None:
        profile.created_at = existing.created_at
    write_profile(vault.profile_path, profile, backups=vault.backups)
    if as_json:
        emit(_profile_json(profile, str(vault.profile_path)))
    else:
        console.print(f"[green]profile saved[/green] → {escape(str(vault.profile_path))}")


@app.command("edit")
def user_edit() -> None:
    """Open the user profile in $EDITOR (creates a default template if missing)."""
    from knowlet.core.user_profile import edit_profile_in_editor

    vault = resolve_vault_or_die()
    try:
        profile = edit_profile_in_editor(vault.profile_path)
    except FileNotFoundError as exc:
        err_console.print(
            f"[red]editor not found:[/red] {escape(str(exc))} — set $EDITOR to a working editor."
        )
        raise typer.Exit(code=2) from exc
    except Exception as exc:
        err_console.print(f"[red]editor failed:[/red] {escape(str(exc))}")
        raise typer.Exit(code=2) from exc
    console.print(f"[green]profile saved[/green] → {escape(str(profile.path))}")
