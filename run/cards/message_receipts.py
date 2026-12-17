"""Named, transaction-scoped operations for inbound message receipts in CardStream."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from run.cards.schema import connection


def _key_parts(key: str) -> tuple[str, str]:
    platform, separator, message_id = key.partition(":")
    return (platform if separator else "", message_id if separator else key)


def _error_text(error: dict[str, Any] | None) -> str | None:
    return (
        json.dumps(error, ensure_ascii=False, separators=(",", ":"))
        if error is not None
        else None
    )


def _error_value(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


@dataclass(frozen=True, slots=True)
class MessageReceipts:
    """Caller supplies non-empty, distinct keys and the business clock."""

    root: Path
    user: str
    max_entries: int
    now: Callable[[], str]

    def claim_many(self, keys: tuple[str, ...]) -> bool:
        with connection(self.root, self.user, write=True) as database:
            placeholders = ",".join("?" for _ in keys)
            if database.execute(
                f"SELECT 1 FROM message_processed_messages WHERE dedupe_key IN ({placeholders}) LIMIT 1",
                keys,
            ).fetchone() is not None:
                return False
            now = self.now()
            for key in keys:
                platform, message_id = _key_parts(key)
                database.execute(
                    """
                    INSERT INTO message_processed_messages(
                        dedupe_key, platform, message_id, status,
                        claimed_at, updated_at, source, session_id, error_json
                    ) VALUES(?, ?, ?, 'processing', ?, ?, '', '', NULL)
                    """,
                    (key, platform, message_id, now, now),
                )
            self._trim(database)
        return True

    def complete_many(
        self, keys: tuple[str, ...], *, status: str, error: dict[str, Any] | None,
    ) -> list[str]:
        """Return missing keys in input order without updating any row on a mismatch."""
        with connection(self.root, self.user, write=True) as database:
            placeholders = ",".join("?" for _ in keys)
            found = {row[0] for row in database.execute(
                f"SELECT dedupe_key FROM message_processed_messages WHERE dedupe_key IN ({placeholders})",
                keys,
            )}
            if len(found) != len(keys):
                return [key for key in keys if key not in found]
            database.execute(
                "UPDATE message_processed_messages SET status=?, updated_at=?, error_json=? "
                f"WHERE dedupe_key IN ({placeholders})",
                (status, self.now(), _error_text(error), *keys),
            )
            self._trim(database)
        return []

    def get(self, key: str) -> dict[str, Any] | None:
        with connection(self.root, self.user) as database:
            row = database.execute(
                "SELECT status, claimed_at, updated_at, error_json FROM message_processed_messages WHERE dedupe_key=?",
                (key,),
            ).fetchone()
        if row is None:
            return None
        return {
            "status": str(row["status"]),
            "claimed_at": str(row["claimed_at"]),
            "updated_at": str(row["updated_at"]),
            "error": _error_value(row["error_json"]),
        }

    def recover_interrupted(self, error: dict[str, Any]) -> list[str]:
        with connection(self.root, self.user, write=True) as database:
            rows = database.execute(
                "SELECT dedupe_key FROM message_processed_messages WHERE status='processing' "
                "ORDER BY updated_at, dedupe_key"
            ).fetchall()
            recovered = [str(row["dedupe_key"]) for row in rows]
            if recovered:
                database.execute(
                    """
                    UPDATE message_processed_messages
                    SET status='failed', updated_at=?, error_json=?
                    WHERE status='processing'
                    """,
                    (self.now(), _error_text(error)),
                )
                self._trim(database)
            return recovered

    def _trim(self, database: sqlite3.Connection) -> None:
        total = int(database.execute(
            "SELECT COUNT(*) FROM message_processed_messages"
        ).fetchone()[0])
        overflow = total - self.max_entries
        if overflow <= 0:
            return
        database.execute(
            """
            DELETE FROM message_processed_messages WHERE dedupe_key IN (
                SELECT dedupe_key FROM message_processed_messages
                WHERE status != 'processing'
                ORDER BY updated_at, dedupe_key LIMIT ?
            )
            """,
            (overflow,),
        )
