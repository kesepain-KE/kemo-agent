"""Find exact duplicates; merge only a pair explicitly confirmed by the user."""
from __future__ import annotations

from hashlib import sha256
import json

from run.memory import contains_sensitive_credential, iso, utc_now
from run.memory.archive import publish_duplicate
from run.memory.replacements import fragment_by_ref, fragment_ref, is_active, pair_snapshot
from run.memory.sources import merge_history_sources
from run.memory.store import connection, database_path, inspect_database
from run.memory.work import WorkLedger
from run.scheduler import SystemCronLease


_LIMIT = 30
_REPORT_KEY = "defrag_duplicate_report"
_PENDING = "FROM memory_work_items WHERE work_type='archive' AND status='pending' AND work_key LIKE 'defrag:%'"


class DefragBusyError(RuntimeError):
    pass


def _lease(root, user):
    key = sha256(user.casefold().encode("utf-8")).hexdigest()[:32]
    lease = SystemCronLease(root, namespace=f"memory-defrag-{key}")
    if not lease.try_acquire():
        raise DefragBusyError("此用户的记忆整理正在运行")
    return lease


def can_merge_duplicate(db, keep, duplicate, now):
    return (
        all(is_active(row, now) and row["tier"] != "permanent" and row["domain"] != "state"
            for row in (keep, duplicate))
        and keep["id"] != duplicate["id"]
        and (keep["tier"], keep["domain"], keep["content"]) ==
            (duplicate["tier"], duplicate["domain"], duplicate["content"])
        and not contains_sensitive_credential(duplicate["content"])
        and not contains_sensitive_credential(duplicate["filename"])
        and not (db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_fact_replacements'").fetchone()
                 and db.execute(
                     "SELECT 1 FROM memory_fact_replacements WHERE older_id IN (?,?) OR newer_id IN (?,?) LIMIT 1",
                     (keep["id"], duplicate["id"], keep["id"], duplicate["id"]),
                 ).fetchone())
    )


def _find_candidates(db, now):
    # Keep the longer-lived entry; a merge does not combine weights or extend expiration.
    rows = db.execute(
        """WITH eligible AS (
               SELECT f.id,f.filename,f.tier,
                      first_value(filename) OVER (PARTITION BY tier,domain,content_hash,content
                           ORDER BY expires_at IS NULL DESC,expires_at DESC,weight DESC,id) AS keep_name
               FROM memory_fragments f
               WHERE tier!='permanent' AND domain!='state' AND (expires_at IS NULL OR expires_at>?)
                 AND NOT EXISTS(SELECT 1 FROM memory_fact_replacements r WHERE r.older_id=f.id)
                 AND NOT EXISTS(SELECT 1 FROM memory_fact_replacements r WHERE r.newer_id=f.id)
           )
           SELECT tier,filename,keep_name FROM eligible WHERE filename!=keep_name
           ORDER BY tier,keep_name,id LIMIT ?""",
        (iso(now), _LIMIT + 1),
    ).fetchall()
    return {
        "pairs": [{"keep_ref": f"{r['tier']}:{r['keep_name']}", "duplicate_ref": fragment_ref(r)}
                  for r in rows[:_LIMIT]],
        "more": len(rows) > _LIMIT,
    }


def latest_duplicate_report(root, user):
    report = {"pairs": [], "more": False, "scanned_at": None, "archive_pending": 0}
    with inspect_database(root, user) as db:
        if db is not None:
            row = db.execute("SELECT value FROM memory_meta WHERE key=?", (_REPORT_KEY,)).fetchone()
            if row:
                report.update(json.loads(row[0]))
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_work_items'").fetchone():
                report["archive_pending"] = db.execute(f"SELECT count(*) {_PENDING}").fetchone()[0]
    return report


def scan_duplicates(root, user, *, now=None):
    """Scheduled discovery, manual discovery, and confirmed writes share one lease."""
    lease = _lease(root, user)
    try:
        current = now or utc_now()
        if not database_path(root, user).is_file():
            return {"pairs": [], "more": False, "scanned_at": iso(current), "archive_pending": 0}
        with connection(root, user) as db:
            report = {**_find_candidates(db, current), "scanned_at": iso(current)}
            jobs = db.execute(
                f"SELECT work_key,payload_json {_PENDING} ORDER BY attempts,item_id LIMIT ?", (_LIMIT,),
            ).fetchall()
        ledger = WorkLedger(root, user)
        for row in jobs:
            _publish(root, user, ledger, row["work_key"], json.loads(row["payload_json"]))
        with connection(root, user, write=True) as db:
            report["archive_pending"] = db.execute(f"SELECT count(*) {_PENDING}").fetchone()[0]
            db.execute("INSERT OR REPLACE INTO memory_meta(key,value) VALUES(?,?)",
                       (_REPORT_KEY, json.dumps(report, ensure_ascii=False)))
        return report
    finally:
        lease.release()


def _publish(root, user, ledger, key, payload):
    try:
        publish_duplicate(root, user, payload)
    except OSError as exc:
        ledger.save(key, payload, error=type(exc).__name__)
        return "pending"
    ledger.save(key, payload, completed=True)
    return "published"


def merge_duplicate(root, user, keep_ref, duplicate_ref, *, snapshot, now=None):
    lease = _lease(root, user)
    try:
        current = now or utc_now()
        stamp = iso(current)
        key = f"defrag:{snapshot}"
        with connection(root, user, write=True) as db:
            existing = db.execute("SELECT status,payload_json FROM memory_work_items WHERE work_key=?",
                                  (key,)).fetchone()
            if existing:
                payload = json.loads(existing["payload_json"])
                if (keep_ref, duplicate_ref) != (payload["keep_ref"], payload["duplicate_ref"]):
                    raise ValueError("归档凭据与记忆引用不符")
            else:
                keep, duplicate = (fragment_by_ref(db, ref) for ref in (keep_ref, duplicate_ref))
                if (keep is None or duplicate is None or snapshot != pair_snapshot(keep, duplicate)
                        or not can_merge_duplicate(db, keep, duplicate, current)):
                    raise ValueError("不再是同层同域、完全相同的有效临时碎片，请重新预览")
                ident = duplicate["id"]
                payload = {
                    "fragment": dict(duplicate), "keep_ref": keep_ref, "duplicate_ref": duplicate_ref,
                    "archived_at": stamp, "archive_key": key,
                    "had_sources": bool(db.execute(
                        "SELECT 1 FROM memory_source_state WHERE fragment_id=?", (ident,)).fetchone()),
                }
                for table in ("memory_weight_events", "memory_source_archives", "memory_source_cards",
                              "memory_important_sources"):
                    payload[table] = [dict(row) for row in db.execute(
                        f"SELECT * FROM {table} WHERE fragment_id=?", (ident,))]
                # Save the before-image and transfer sources in the same commit
                # that removes the duplicate. Markdown is a retryable export.
                db.execute(
                    """INSERT INTO memory_work_items(work_type,work_key,payload_json,created_at,updated_at)
                       VALUES('archive',?,?,?,?)""",
                    (key, json.dumps(payload, ensure_ascii=False), stamp, stamp),
                )
                merge_history_sources(db, ident, keep["id"])
                db.execute("DELETE FROM memory_fragments WHERE id=?", (ident,))
                db.execute("DELETE FROM memory_meta WHERE key=?", (_REPORT_KEY,))
        export = ("published" if existing and existing["status"] == "completed"
                  else _publish(root, user, WorkLedger(root, user), key, payload))
        return {"status": "merged", "keep_ref": keep_ref, "duplicate_ref": duplicate_ref,
                "archive_export": export, "archive_id": key}
    finally:
        lease.release()
