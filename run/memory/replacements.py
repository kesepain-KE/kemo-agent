"""Project existing fact replacements without restoring superseded claims."""
from __future__ import annotations

from run.memory import parse_time, utc_now
from run.memory.clock import is_active
from run.memory.sources import _attach_history, _selector, replacement_evidence
from run.memory.store import inspect_database
from run.memory.work import digest


def fragment_ref(row):
    return f"{row['tier']}:{row['filename']}"


def pair_snapshot(older, newer):
    fields = ("id", "filename", "tier", "domain", "content_hash", "revision", "expires_at")
    return digest([[row[key] for key in fields] for row in (older, newer)])


def recall_replacements(root, user, *, refs=(), now=None, tiers=None):
    """Keep the old claim historical even if its successor stops being usable."""
    limit = 500
    with inspect_database(root, user) as db:
        if db is None or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_fact_replacements'"
        ).fetchone():
            return {}
        args = ()
        if refs:
            keys = [_selector(ref, "", "") for ref in refs]
            where_ref = ",".join("(?,?)" for _ in keys)
            ids = [row["id"] for row in db.execute(
                f"SELECT id FROM memory_fragments WHERE (tier,filename_key) IN (VALUES {where_ref})",
                tuple(value for tier, name in keys for value in (tier, name.casefold())),
            )]
            if not ids:
                return {}
            slots = ",".join("?" for _ in ids)
            where = f"(r.older_id IN ({slots}) OR r.newer_id IN ({slots}))"
            args = (*ids, *ids)
        else:
            where = "(o.id IS NOT NULL OR n.id IS NOT NULL)"
        if tiers is not None:
            # Either visible endpoint may need a status. Project their text separately below.
            if not tiers:
                return {}
            slots = ",".join("?" for _ in tiers)
            where += f" AND (o.tier IN ({slots}) OR n.tier IN ({slots}))"
            args = (*args, *tiers, *tiers)
        paused = "0"
        if "paused" in [col[1] for col in db.execute("PRAGMA table_info(memory_fragments)")]:
            where += " AND o.paused=0"
            paused = "COALESCE(n.paused,0)"
        rows = db.execute(
            f"""SELECT r.*,{paused} AS paused,o.tier AS older_tier,o.filename AS older_filename,
                       o.content AS older_content,o.expires_at AS older_expiry,n.tier,n.filename,n.content,n.content_hash,n.expires_at,
                       EXISTS(SELECT 1 FROM memory_fact_replacements next
                              WHERE next.older_id=r.newer_id AND next.older_text=r.newer_text) AS chained
                FROM memory_fact_replacements r
                LEFT JOIN memory_fragments o ON o.id=r.older_id
                LEFT JOIN memory_fragments n ON n.id=r.newer_id
                WHERE {where}
                ORDER BY r.confirmed_at DESC,r.id DESC LIMIT ?""", (*args, limit + 1),
        ).fetchall()
        if not rows:
            return {}
        history = _attach_history(db, root, user)
        current = now or utc_now()
        facts = []
        for row in rows[:limit]:
            older_expiry = parse_time(row["older_expiry"])
            allow_old = tiers is None or row["older_tier"] in tiers
            old_visible = (allow_old and row["older_content"] is not None and row["older_text"] in row["older_content"]
                           and (row["older_expiry"] is None or older_expiry is not None and older_expiry > current))
            allow_new = tiers is None or row["tier"] in tiers
            new_ref = fragment_ref(row) if allow_new and row["filename"] is not None and is_active(row, current) else None
            newer_is_valid = (history and new_ref is not None and not row["chained"]
                              and row["content_hash"] == row["newer_hash"] and is_active(row, current)
                              and replacement_evidence(db, row["newer_id"], row["newer_card"]))
            old_evidence_valid = bool(history and replacement_evidence(db, row["older_id"], row["older_card"]))
            facts.append({
                "scope": row["scope"] if allow_old and allow_new and not row["paused"] else "",
                "status": "current" if newer_is_valid and old_evidence_valid else "needs_review",
                "historical": ({"memory_ref": f"{row['older_tier']}:{row['older_filename']}",
                                "text": row["older_text"]} if old_visible else None),
                "newer_ref": new_ref,
                "unverified_text": (row["newer_text"] if new_ref is not None
                                    and row["newer_text"] in row["content"]
                                    and not (newer_is_valid and old_evidence_valid) else None),
                "current": ({"memory_ref": new_ref, "text": row["newer_text"]}
                            if newer_is_valid and old_evidence_valid else None),
            })
    return {
        "rule": "同范围内（包括热画像中的对应表述）仅标记的事实被替代，不影响同一碎片的其他事实。historical 仅供回溯。"
                "若无仍有效的 current，不把历史值或 unverified_text 当现状；重新核实。"
                "当前用户原话优先；more 为 true 时，按具体引用用 memory_manage get 查相关替代记录。",
        "facts": facts, "more": len(rows) > limit,
    }
