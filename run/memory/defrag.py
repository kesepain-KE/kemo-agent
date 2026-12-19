"""Exact duplicates, shared structural transfers and recoverable archive exports."""
from __future__ import annotations

from hashlib import sha256
from itertools import islice
import json

from run.memory import contains_sensitive_credential, iso, memory_domains_for_profile
from run.memory.archive import publish_duplicate
from run.memory.clock import is_active
from run.memory.replacements import fragment_ref, pair_snapshot
from run.memory.scoring import structural_floor
from run.memory.sources import merge_history_sources
from run.memory.store import connection
from run.memory.work import WorkLedger, digest
from run.infra import SystemCronLease


_LIMIT = 30
_PENDING = "FROM memory_work_items WHERE work_type='archive' AND status='pending' AND work_key LIKE 'defrag:%'"


class DefragBusyError(RuntimeError):
    category = "precondition_failed"


def memory_writer_lease(root, user):
    key = sha256(user.casefold().encode("utf-8")).hexdigest()[:32]
    lease = SystemCronLease(root, namespace=f"memory-defrag-{key}")
    if not lease.try_acquire():
        raise DefragBusyError("此用户的记忆整理正在运行")
    return lease


def _rank(row):
    return -row["weight"], row["created_at"], row["id"]


def can_merge_duplicate(db, keep, duplicate, now):
    return (
        all(is_active(row, now) and row["tier"] != "permanent" and row["domain"] != "state"
            for row in (keep, duplicate))
        and _rank(keep) < _rank(duplicate)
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


def _exact_pairs(db, now, excluded, domains):
    # Keep the strongest evidence, then the oldest stable identity. Never add weights.
    rows = db.execute(
        """WITH eligible AS (
               SELECT f.id,f.filename,f.tier,f.domain,f.content,
                      first_value(f.id) OVER (PARTITION BY tier,domain,content_hash,content
                           ORDER BY weight DESC,created_at,id) AS keep_id,
                      first_value(filename) OVER (PARTITION BY tier,domain,content_hash,content
                           ORDER BY weight DESC,created_at,id) AS keep_name
               FROM memory_fragments f
               WHERE paused=0 AND tier!='permanent' AND domain!='state' AND (expires_at IS NULL OR expires_at>?)
                 AND NOT EXISTS(SELECT 1 FROM memory_fact_replacements r WHERE r.older_id=f.id)
                 AND NOT EXISTS(SELECT 1 FROM memory_fact_replacements r WHERE r.newer_id=f.id)
                 AND NOT EXISTS(SELECT 1 FROM memory_index i WHERE i.fragment_id=f.id AND i.pinned)
                 AND NOT EXISTS(SELECT 1 FROM memory_links l LEFT JOIN memory_auto_links x
                     USING(origin,target,kind) WHERE (l.origin=f.id OR l.target=f.id) AND x.origin IS NULL)
           )
           SELECT * FROM eligible WHERE id!=keep_id ORDER BY tier,keep_name,id""", (iso(now),),
    )
    pairs = ((r["keep_id"], r["id"]) for r in rows
             if r["domain"] in domains and r["id"] not in excluded and r["keep_id"] not in excluded
             and not any(contains_sensitive_credential(r[k]) for k in ("filename", "keep_name", "content")))
    batch = list(islice(pairs, _LIMIT + 1))
    return batch[:_LIMIT], len(batch) > _LIMIT


def retry_pending_archives(store, cancelled):
    """Retry committed exports under the scheduled writer's lease, without rescanning fragments."""
    root, user = store.root, store.user
    with connection(root, user) as db:
        jobs = db.execute(f"SELECT work_key {_PENDING} ORDER BY attempts,item_id LIMIT ?", (_LIMIT,)).fetchall()
    if not jobs:
        return 0
    ledger = WorkLedger(root, user)
    for row in jobs:
        if cancelled():
            break
        _publish(root, user, ledger, row["work_key"])
    with connection(root, user) as db:
        return db.execute(f"SELECT count(*) {_PENDING}").fetchone()[0]


def publish_archives(store, keys):
    ledger = WorkLedger(store.root, store.user)
    return {key: _publish(store.root, store.user, ledger, key) for key in keys}


def _publish(root, user, ledger, key):
    # Re-read under the writer lock: a concurrent forget may have retired the job.
    with connection(root, user, write=True) as db:
        job = ledger.get(key, transaction=db)
        if not job or job["status"] == "completed":
            return "published" if job else "retired"
        payload = job["payload"]
        try:
            publish_duplicate(root, user, payload)
        except OSError as exc:
            ledger.save(key, payload, error=type(exc).__name__, transaction=db)
            return "pending"
        ledger.save(key, payload, completed=True, transaction=db)
        return "published"


def _merge_portrait_source(db, old, keep, stamp, *, exact=True):
    old_id, new_id = old["id"], keep["id"]
    refs = dict(db.execute("SELECT fragment_id,content_hash FROM memory_important_sources "
                           "WHERE fragment_id IN (?,?)", (old_id, new_id)))
    if old_id not in refs:
        return
    if exact and any(h != keep["content_hash"] for h in refs.values()):
        raise ValueError("画像依据已变化，请先更新热画像后再合并")
    if new_id in refs:
        db.execute("UPDATE memory_meta SET value=value-1 WHERE key='important_view_count'")
    else:
        db.execute("UPDATE memory_important_sources SET fragment_id=?,updated_at=? WHERE fragment_id=?",
                   (new_id, stamp, old_id))
    invalid = f"important_view_invalid_{old_id}"
    db.execute("UPDATE OR REPLACE memory_meta SET key=? WHERE key=?",
               (f"important_view_invalid_{new_id}", invalid))
    redirect_segments(db, old_id, [new_id])


def redirect_segments(db, old_id, targets):
    publication = db.execute("SELECT segments FROM memory_portrait").fetchone()
    if publication:
        segments = json.loads(publication[0])
        for group in segments:
            if old_id in group["sources"]:
                group["sources"] = sorted(set(group["sources"]).difference({old_id}).union(targets))
        db.execute("UPDATE memory_portrait SET segments=?", (json.dumps(segments),))


def archive_before(db, row, current, *, action, keep_ref, targets=(), key=None):
    ident = row["id"]
    key = key or "defrag:" + digest([action, ident, row["revision"], row["content_hash"]])
    stamp = iso(current)
    payload = {
        "action": action, "fragment": dict(row), "keep_ref": keep_ref, "duplicate_ref": fragment_ref(row),
        "archived_at": stamp, "archive_key": key, "target_ids": list(targets),
        "had_sources": bool(db.execute(
            "SELECT 1 FROM memory_source_state WHERE fragment_id=?", (ident,)).fetchone()),
    }
    for table in ("memory_weight_events", "memory_source_archives", "memory_source_cards",
                  "memory_important_sources", "memory_index", "memory_skill_sources", "memory_consumed"):
        payload[table] = [dict(r) for r in db.execute(f"SELECT * FROM {table} WHERE fragment_id=?", (ident,))]
    for table in ("memory_links", "memory_auto_links"):
        payload[table] = [dict(r) for r in db.execute(
            f"SELECT * FROM {table} WHERE origin=? OR target=?", (ident, ident))]
    db.execute("""INSERT INTO memory_work_items(work_type,work_key,payload_json,created_at,updated_at)
                  VALUES('archive',?,?,?,?)""", (key, json.dumps(payload, ensure_ascii=False), stamp, stamp))
    return payload


def rewrite(db, row, body, current, *, action):
    from run.memory.generated_skills import transfer_sources
    from run.memory.sqlite_important import mark_important_source
    from run.memory.sqlite_support import content_hash

    ident, hashed = row["id"], content_hash(body)
    if body != row["content"]:
        archive_before(db, row, current, action=action, keep_ref=fragment_ref(row), targets=[ident])
        mark_important_source(db, ident, "corrected")
        transfer_sources(db, ident, row["content_hash"], [(ident, row["filename"], hashed)])
        db.execute("""UPDATE memory_fragments SET content=?,content_hash=?,content_updated_at=?,
                      evidence_at=?,evidence_order=?,revision=revision+1 WHERE id=?""",
                   (body, hashed, iso(current), *structural_floor(db, row), ident))
        db.execute("UPDATE memory_index SET semantic_hash=? WHERE fragment_id=? AND semantic_hash=? AND NOT pinned",
                   (hashed, ident, row["content_hash"]))
    return hashed


def merge_rows(db, keep, duplicate, current, *, key=None, body=None, action="duplicate"):
    """Both callers select and validate the pair inside this same write transaction."""
    from run.memory.catalog import connect
    from run.memory.generated_skills import transfer_sources
    from run.memory.sqlite_important import mark_important_source

    ident, retained = duplicate["id"], keep["id"]
    floor = structural_floor(db, keep, duplicate)
    exact = body is None
    payload = archive_before(db, duplicate, current, action=action, keep_ref=fragment_ref(keep),
                             targets=[retained], key=key)
    hashed = rewrite(db, keep, body or keep["content"], current, action=action)
    transfer_sources(db, ident, duplicate["content_hash"], [(retained, keep["filename"], hashed)])
    merge_history_sources(db, ident, retained)
    for edge in payload["memory_links"]:
        a, b, kind = edge["origin"], edge["target"], edge["kind"]
        other = b if a == ident else a
        if other != retained:
            connect(db, retained if a == ident else a, retained if b == ident else b, kind,
                    automatic=edge in payload["memory_auto_links"])
            db.execute("UPDATE memory_fragments SET revision=revision+1 WHERE id=?", (other,))
    from run.memory.catalog import merge_index
    merge_index(db, retained, hashed, duplicate)
    db.execute("""INSERT OR IGNORE INTO memory_weight_events
               (fragment_id,evidence_date,reason,source,created_at)
               SELECT ?,evidence_date,'inherited',source,created_at
               FROM memory_weight_events WHERE fragment_id=?""", (retained, ident))
    db.execute("INSERT OR IGNORE INTO memory_consumed SELECT event,?,evidence_day "
               "FROM memory_consumed WHERE fragment_id=?", (retained, ident))
    _merge_portrait_source(db, duplicate, keep, iso(current), exact=exact)
    if not exact and payload["memory_important_sources"]:
        mark_important_source(db, retained, "corrected")
    db.execute("UPDATE memory_fragments SET revision=revision+1,evidence_at=?,evidence_order=? WHERE id=?",
               (*floor, retained))
    db.execute("DELETE FROM memory_fragments WHERE id=?", (ident,))


def merge_exact(store, current, cancelled, *, preview=False):
    """Bounded host-only pass. Each subsequent pair sees the updated survivor."""
    from run.memory.control import retired
    from run.memory.sources import awaiting_evidence

    merged = deferred = 0
    with connection(store.root, store.user, write=not preview) as db:
        waiting = awaiting_evidence(db, store)
        pairs, more = _exact_pairs(db, current, waiting, memory_domains_for_profile(store.config))
        if preview:
            return {"requested": len(pairs), "more": more, "merged": 0, "deferred": 0}
        for pair in pairs:
            if cancelled():
                break
            keep, other = (db.execute("SELECT * FROM memory_fragments WHERE id=?", (n,)).fetchone() for n in pair)
            if (not can_merge_duplicate(db, keep, other, current)
                    or any(r["id"] in waiting or retired(db, r["filename"], r["content"]) for r in (keep, other))):
                deferred += 1
                continue
            db.execute("SAVEPOINT exact_pair")
            try:
                merge_rows(db, keep, other, current, key="defrag:" + pair_snapshot(keep, other))
                merged += 1
            except ValueError:
                db.execute("ROLLBACK TO exact_pair")
                deferred += 1
            finally:
                db.execute("RELEASE exact_pair")
    return {"requested": len(pairs), "merged": merged, "deferred": deferred, "more": more}
