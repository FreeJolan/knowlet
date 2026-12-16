"""Machine-readable output contract for the CLI (ADR-0030 §2).

A command that takes ``--json`` calls :func:`set_json_mode` first. In
JSON mode:

- success prints exactly one JSON document to stdout (:func:`emit`);
- failure prints ``{"error": {"code", "message", "hint"?, ...}}`` to
  stderr and exits non-zero (:func:`fail`);
- nothing prompts. A destructive command that needs confirmation and
  did not get ``--yes`` fails with ``confirmation_required`` instead
  (:func:`confirm_or_fail`). The same applies whenever stdin is not a
  terminal, so a command run by an agent never hangs on a prompt.

Human mode keeps the existing Rich output and messages.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any, NoReturn

import typer
from rich.markup import escape
from rich.prompt import Confirm

from knowlet.cli._common import console, err_console

JsonOpt = Annotated[bool, typer.Option("--json", help="Print machine-readable JSON.")]

# Exit codes: 1 = the operation failed (not found, conflict, bad input);
# 2 = the request itself is ambiguous or the environment is unusable
# (ambiguous id prefix, no vault). Matches the codes the CLI already used.
EXIT_FAILED = 1
EXIT_UNUSABLE = 2

_json_mode = False


def set_json_mode(on: bool) -> None:
    global _json_mode
    _json_mode = on


def json_mode() -> bool:
    return _json_mode


def emit(data: Any) -> None:
    """Print one JSON document. Compact when piped (what agents see),
    indented on a terminal."""
    if sys.stdout.isatty():
        text = json.dumps(data, ensure_ascii=False, indent=2)
    else:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def fail(
    code: str,
    message: str,
    *,
    hint: str | None = None,
    exit_code: int = EXIT_FAILED,
    human: str | None = None,
    **details: Any,
) -> NoReturn:
    """Report an error and exit. ``human`` overrides the Rich text shown
    outside JSON mode (defaults to ``message`` in red)."""
    if _json_mode:
        err: dict[str, Any] = {"code": code, "message": message}
        if hint:
            err["hint"] = hint
        err.update(details)
        sys.stderr.write(json.dumps({"error": err}, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    else:
        err_console.print(human if human is not None else f"[red]{escape(message)}[/red]")
        if hint:
            err_console.print(f"[dim]{escape(hint)}[/dim]")
    raise typer.Exit(code=exit_code)


def confirm_or_fail(question: str, *, yes: bool) -> bool:
    """True when the caller may go ahead; False when the person declined.

    JSON mode never prompts and requires ``--yes``. Human mode prompts
    (stdin may be a pipe that answers), and a prompt nobody can answer —
    stdin closed, as under most agents — fails instead of crashing."""
    if yes:
        return True
    if not _json_mode:
        try:
            return bool(Confirm.ask(question, default=False))
        except EOFError:
            pass
    fail(
        "confirmation_required",
        "this command needs confirmation",
        hint="re-run with --yes",
    )


def say(message: str) -> None:
    """Human-mode status line; silent in JSON mode."""
    if not _json_mode:
        console.print(message)


@contextmanager
def invalid_input_errors(*types: type[BaseException]) -> Iterator[None]:
    """Map the given exception types to an ``invalid_input`` failure."""
    try:
        yield
    except types as exc:
        fail("invalid_input", str(exc))
