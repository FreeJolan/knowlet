"""The user's text editor ($EDITOR / $VISUAL), shared by every "open in
editor" path (CLI drafts / mining / user edit, chat sediment)."""

from __future__ import annotations

import os
import shlex
from pathlib import Path

DEFAULT_EDITOR = "vi"


def editor_command(path: Path, *, env_vars: tuple[str, ...] = ("EDITOR",)) -> list[str]:
    """argv that opens ``path`` in the editor named by the first non-empty
    variable in ``env_vars`` (``vi`` if none).

    The value is split the way a shell would, as git does, so editors that
    need flags (``code --wait``, ``subl -w``) or a quoted path work instead
    of being looked up as one executable name."""
    editor = next(
        (os.environ[name] for name in env_vars if os.environ.get(name, "").strip()),
        DEFAULT_EDITOR,
    )
    try:
        argv = shlex.split(editor)
    except ValueError:  # unbalanced quotes: keep the old one-program behaviour
        argv = [editor]
    return [*argv, str(path)]
