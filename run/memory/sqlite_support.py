"""Stateless helpers shared by the SQLite memory store."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from pathlib import Path
from typing import Any


_STORE_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_STORE_LOCKS_GUARD = threading.Lock()


def _store_lock(root: Path, user: str) -> threading.RLock:
    key = (str(root.resolve()).casefold(), user)
    with _STORE_LOCKS_GUARD:
        return _STORE_LOCKS.setdefault(key, threading.RLock())


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def filename_key(filename: str) -> str:
    return filename.casefold()


def row_meta(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "weight": int(row["weight"]),
        "created_at": str(row["created_at"]),
        "content_updated_at": str(row["content_updated_at"]),
        "updated_at": str(row["content_updated_at"]),
        "last_used_at": row["last_used_at"],
        "last_weight_date": row["last_weight_date"],
        "tier_entered_at": str(row["tier_entered_at"]),
        "expires_at": row["expires_at"],
    }


def entry_from_row(row: sqlite3.Row, *, snapshot: bool = False) -> dict[str, Any]:
    return {
        **({"id": f"f{row['id']}", "revision": row["revision"]} if snapshot else {}),
        "filename": str(row["filename"]),
        "content": str(row["content"]),
        "tier": str(row["tier"]),
        **({"domain": str(row["domain"])} if row["domain"] != "fact" else {}),
        **row_meta(row),
    }
