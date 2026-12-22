"""Classification coverage is derived from live sources, not from the portrait's publication status."""
from __future__ import annotations

import json

from run.memory import clock
from run.memory.sqlite_support import content_hash


# Join on fragment id only. Stale labels must never reach a reader or the model.
INDEX_FIELDS = """
    CASE WHEN i.semantic_hash=f.content_hash THEN i.tags END AS tags,
    CASE WHEN i.semantic_hash=f.content_hash THEN i.priority END AS priority,
    CASE WHEN i.pinned THEN 'protected'
         WHEN i.fragment_id IS NULL THEN 'missing'
         WHEN i.semantic_hash!=f.content_hash THEN 'stale'
         WHEN i.tags='[]' THEN 'missing'
         ELSE 'classified' END AS classification_state"""
REQUIRED = ("missing", "stale")
# This is a bounded retry hint, never the authority on whether a row needs review.
_MAX_HINTS = 512


def pending(db):
    row = db.execute("SELECT value FROM memory_meta WHERE key='classification_pending'").fetchone()
    return {r["fragment_id"]: r for r in json.loads(row[0])} if row else {}


def _save(db, entries):
    if entries:
        db.execute("INSERT OR REPLACE INTO memory_meta VALUES('classification_pending',?)",
                   (json.dumps(entries, separators=(",", ":")),))
    else:
        db.execute("DELETE FROM memory_meta WHERE key='classification_pending'")


def discard(db, ids):
    entries = pending(db)
    if entries.keys() & ids:
        _save(db, [v for k, v in entries.items() if k not in ids])


def record(db, before, after, results, deferred, now, *, conflicts=()):
    """Reconcile once per transaction, after links/classification have advanced row revisions."""
    required = {r["id"] for r in before if r["classification_required"]}
    applied = {r["id"] for r in results if r["action"] == "classify" and r["status"] == "applied"}
    rejected = {r["id"] for r in results if r["status"] == "needs_review"}
    postponed = {r["id"] for r in deferred} - set(conflicts)
    previous = pending(db)
    stamp = clock.iso(now)
    hints = []
    count = 0
    for row in after:
        if not row["classification_required"]:
            continue
        count += 1
        if len(hints) == _MAX_HINTS:
            continue
        ident = row["id"]
        hashed = content_hash(row["content"])
        prior = previous.get(ident, {})
        reason = row["classification_state"]
        if ident in conflicts:
            reason = "conflict"
        elif ident in rejected:
            reason = "rejected"
        elif ident in postponed:
            reason = "deferred"
        # Model-provided free text is validated but never copied into logs or durable hints.
        hints.append({"fragment_id": ident, "revision": row["revision"], "content_hash": hashed,
                      "reason": reason, "last_attempt": stamp,
                      "first_seen": prior["first_seen"] if prior.get("content_hash") == hashed else stamp})
    _save(db, hints)
    stats = {"classification_required": len(required),
             "classification_applied": len(required & applied),
             "classification_deferred": len(required & postponed),
             "classification_failed": len(required - applied - postponed),
             "classification_pending": count}
    db.execute("INSERT OR REPLACE INTO memory_meta VALUES('classification_last',?)", (json.dumps(stats),))
    return stats
