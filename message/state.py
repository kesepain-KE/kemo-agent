"""SQLite-backed inbound-message idempotency state."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from run.cards import MessageReceipts


class MessageStateError(RuntimeError):
    pass


_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(root: Path, user: str) -> threading.RLock:
    key = (str(root.resolve()).casefold(), user)
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize(keys: tuple[str, ...]) -> tuple[str, ...]:
    normalized = tuple(dict.fromkeys(str(key).strip() for key in keys if str(key).strip()))
    if not normalized:
        raise MessageStateError("消息幂等键不能为空")
    return normalized


class ProcessedMessageStore:
    """Store inbound-message idempotency state in the user's history database."""

    def __init__(self, root: Path, user: str, *, max_entries: int = 2000) -> None:
        self.root = root.resolve()
        self.user = user
        self.max_entries = max(1, int(max_entries))
        self._lock = _lock_for(self.root, user)

    @contextmanager
    def _receipts(self) -> Iterator[MessageReceipts]:
        with self._lock:
            try:
                yield MessageReceipts(self.root, self.user, self.max_entries, _now)
            except sqlite3.Error as exc:
                raise MessageStateError(f"消息状态数据库不可用：{exc}") from exc

    def claim(self, key: str) -> bool:
        return self.claim_many((key,))

    def claim_many(self, keys: tuple[str, ...]) -> bool:
        normalized = _normalize(keys)
        with self._receipts() as receipts:
            return receipts.claim_many(normalized)

    def complete(self, key: str, *, status: str, error: dict[str, Any] | None = None) -> None:
        self.complete_many((key,), status=status, error=error)

    def complete_many(
        self,
        keys: tuple[str, ...],
        *,
        status: str,
        error: dict[str, Any] | None = None,
    ) -> None:
        if status not in {"completed", "failed"}:
            raise MessageStateError(f"终态无效：{status!r}")
        normalized = _normalize(keys)
        with self._receipts() as receipts:
            missing = receipts.complete_many(normalized, status=status, error=error)
            if missing:
                raise MessageStateError(f"消息尚未领取：{', '.join(missing)}")

    def get(self, key: str) -> dict[str, Any] | None:
        with self._receipts() as receipts:
            return receipts.get(key)

    def recover_interrupted(self) -> list[str]:
        """Mark in-progress records failed; never replay possible side effects."""
        with self._receipts() as receipts:
            return receipts.recover_interrupted({
                "message": "宿主重启时消息仍在处理中；为避免重复副作用，不自动重放",
                "phase": "recovery",
            })
