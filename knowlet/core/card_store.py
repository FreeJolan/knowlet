"""CardStore — filesystem operations for Cards.

Mirror of `knowlet/core/vault.py` (which handles Notes), but for the JSON
Card layer at `<vault>/cards/`. Kept separate because Cards have a different
shape (structured fields + FSRS state) and a different lifecycle (review-
driven, not edit-driven).
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from knowlet.core.card import Card, parse_due
from knowlet.core.note import now_iso

CARDS_DIR = "cards"

log = logging.getLogger(__name__)


class CardStore:
    """All Card I/O lives here. The Vault hands out the directory; this class
    owns the per-file atomic write, the listing, and the due-filter logic."""

    def __init__(self, root: Path):
        self.root = root  # = vault.cards_dir

    @property
    def dir(self) -> Path:
        return self.root

    # ---------------------------------------------------------- discovery

    def iter_card_paths(self) -> Iterator[Path]:
        if not self.root.exists():
            return iter(())
        return (p for p in self.root.glob("*.json") if p.is_file())

    def list_cards(self) -> list[Card]:
        """Every readable card. One malformed file (non-UTF-8 bytes, invalid
        JSON, a non-object payload such as `[]`) is skipped with a warning
        instead of breaking every listing / review."""
        cards: list[Card] = []
        for p in self.iter_card_paths():
            try:
                payload = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError(f"expected a JSON object, got {type(payload).__name__}")
                card = Card.from_dict(payload)
            except (OSError, ValueError, TypeError) as exc:  # JSON/Unicode errors are ValueError
                log.warning("skipping unreadable card file %s: %s", p, exc)
                continue
            card.path = p
            cards.append(card)
        return cards

    def list_due(self, now: datetime | None = None, limit: int | None = None) -> list[Card]:
        """Cards whose `due` <= now. New cards (empty FSRS state) count as due."""
        if now is None:
            now = datetime.now(UTC)
        due: list[tuple[datetime, Card]] = []
        for c in self.list_cards():
            try:
                at = parse_due(c)
            except (TypeError, ValueError, AttributeError) as exc:
                log.warning("skipping card %s with unreadable due date: %s", c.path or c.id, exc)
                continue
            if at <= now:
                due.append((at, c))
        due.sort(key=lambda pair: pair[0])  # earliest due first
        out = [c for _, c in due]
        if limit is not None:
            out = out[: int(limit)]
        return out

    def get(self, card_id: str) -> Card | None:
        path = self.root / f"{card_id}.json"
        if not path.exists():
            return None
        return Card.from_file(path)

    # ---------------------------------------------------------- write

    def save(self, card: Card) -> Path:
        """Atomically write `<root>/<id>.json`."""
        self.root.mkdir(parents=True, exist_ok=True)
        card.updated_at = now_iso()
        target = self.root / card.filename
        card.path = target
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_text(
            json.dumps(card.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(target)
        self._queue_sync(target)
        return target

    def delete(self, card_id: str) -> bool:
        path = self.root / f"{card_id}.json"
        if not path.exists():
            return False
        os.unlink(path)
        self._queue_delete_sync(path)
        return True

    def _vault_root(self) -> Path | None:
        if self.root.name != CARDS_DIR:
            return None
        return self.root.parent

    def _queue_sync(self, path: Path) -> None:
        vault_root = self._vault_root()
        if vault_root is None:
            return
        from knowlet.core.sync.tracked_files import queue_syncable_vault_file_if_authenticated

        queue_syncable_vault_file_if_authenticated(vault_root=vault_root, path=path)

    def _queue_delete_sync(self, path: Path) -> None:
        vault_root = self._vault_root()
        if vault_root is None:
            return
        from knowlet.core.sync.tracked_files import (
            queue_syncable_vault_file_delete_if_authenticated,
        )

        queue_syncable_vault_file_delete_if_authenticated(vault_root=vault_root, path=path)
