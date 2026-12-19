"""Deterministic tier reconciliation; semantics and skills run in the review job."""
from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from provider.factory import create_provider
from run.memory import MemoryStore, reconcile


def scan_and_promote(
    *,
    root: Path,
    user: str,
    config: dict[str, Any],
    provider_factory: Callable[[dict[str, Any]], Any] = create_provider,
    cancel_event: threading.Event | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    store = MemoryStore(root, user, config)
    errors: list[dict[str, Any]] = []
    if cancel_event is not None and cancel_event.is_set():
        return {"status": "cancelled", "requested": 0, "deleted": [], "promotions": []}
    result = store.review_due(now=now, errors=errors, cancel_event=cancel_event)
    reconcile(root, user)
    applied = result["upgraded"]
    cancelled = cancel_event is not None and cancel_event.is_set()
    return {"status": "cancelled" if cancelled else ("partial" if errors else "completed"),
            "requested": len(applied), "deleted": result["deleted"], "applied": applied,
            "promotions": [{"filename": name} for name in applied], "errors": errors}
