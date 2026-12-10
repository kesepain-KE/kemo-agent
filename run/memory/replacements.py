"""Review a pair of facts without rewriting the fragments that contain them."""
from __future__ import annotations

from run.memory import contains_sensitive_credential, iso, parse_time, utc_now
from run.memory.sources import _attach_history, _selector, replacement_evidence
from run.memory.store import connection, inspect_database
from run.memory.work import digest


def fragment_by_ref(db, ref):
    tier, filename = _selector(ref, "", "")
    return db.execute(
        "SELECT * FROM memory_fragments WHERE tier=? AND filename_key=?",
        (tier, filename.casefold()),
    ).fetchone()


def fragment_ref(row):
    return f"{row['tier']}:{row['filename']}"


def is_active(row, now):
    if row is None:
        return False
    expires = parse_time(row["expires_at"])
    return row["expires_at"] is None or expires is not None and expires > now


def pair_snapshot(older, newer):
    fields = ("id", "filename", "tier", "domain", "content_hash", "revision", "expires_at")
    return digest([[row[key] for key in fields] for row in (older, newer)])


def _pair(db, older_ref, newer_ref):
    older, newer = (fragment_by_ref(db, ref) for ref in (older_ref, newer_ref))
    if older is None or newer is None:
        raise FileNotFoundError("记忆不存在、已换层或引用已失效")
    if older["id"] == newer["id"]:
        raise ValueError("请选择两条不同的记忆")
    return older, newer


def _evidence(db, row, card_id=""):
    return [dict(card) for card in replacement_evidence(db, row["id"], card_id, include_text=True)
            if card["content"] and len(card["content"]) <= 4000
            and parse_time(card["created_at"]) is not None
            and not contains_sensitive_credential(card["content"])]


def preview_replacement(root, user, older_ref, newer_ref, *, now=None):
    """Return a bounded comparison of two exact refs and accessible user RAW."""
    with inspect_database(root, user) as db:
        if db is None:
            raise FileNotFoundError("记忆不存在")
        older, newer = _pair(db, older_ref, newer_ref)
        current = now or utc_now()
        history = _attach_history(db, root, user)
        sides = []
        for row in (older, newer):
            sides.append({
                "memory_ref": fragment_ref(row), "domain": row["domain"],
                "content": row["content"], "active": is_active(row, current),
                "evidence": _evidence(db, row) if history else [],
            })
        older_times = [parse_time(item["created_at"]) for item in sides[0]["evidence"]]
        newer_times = [parse_time(item["created_at"]) for item in sides[1]["evidence"]]
        can_confirm = (
            older["domain"] == newer["domain"]
            and all(side["active"] and side["evidence"] for side in sides)
            and any(left < right for left in older_times for right in newer_times
                    if left is not None and right is not None)
        )
        from run.memory.defrag import can_merge_duplicate
        return {"status": "needs_review", "can_confirm": can_confirm,
                "can_merge": can_merge_duplicate(db, older, newer, current),
                "snapshot": pair_snapshot(older, newer), "older": sides[0], "newer": sides[1]}


def confirm_replacement(root, user, older_ref, newer_ref, *, snapshot, scope,
                        older_text, newer_text, older_card, newer_card, now=None):
    """Record a user's explicit interpretation. No fragment or RAW is modified."""
    scope, older_text, newer_text = scope.strip(), older_text.strip(), newer_text.strip()
    for value, limit in ((scope, 120), (older_text, 300), (newer_text, 300)):
        if not 1 <= len(value) <= limit or contains_sensitive_credential(value):
            raise ValueError("范围和事实须为非空、限长且不含凭据的文本")
    if older_text == newer_text:
        raise ValueError("两个事实相同，不属于替代")
    current = now or utc_now()
    with connection(root, user, write=True) as db:
        older, newer = _pair(db, older_ref, newer_ref)
        if snapshot != pair_snapshot(older, newer):
            raise ValueError("记忆已变化，请重新预览")
        if (older["domain"] != newer["domain"] or not all(is_active(r, current) for r in (older, newer))
                or older_text not in older["content"] or newer_text not in newer["content"]):
            raise ValueError("仅能确认同域未到期记忆中的原有事实")
        if not older_card or not newer_card or not _attach_history(db, root, user):
            raise ValueError("两边都需要有效用户原话")
        left, right = _evidence(db, older, older_card), _evidence(db, newer, newer_card)
        left_time = parse_time(left[0]["created_at"]) if left else None
        right_time = parse_time(right[0]["created_at"]) if right else None
        if (left_time is None or right_time is None or left_time >= right_time):
            raise ValueError("两边须各有仍可读取的用户原话，且替代证据必须更晚")
        db.execute(
            """INSERT INTO memory_fact_replacements(
                   older_id, older_text, older_card, newer_id, newer_text, newer_hash, newer_card, scope, confirmed_at
               ) VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(older_id,older_text) DO UPDATE SET
                   older_card=excluded.older_card,newer_id=excluded.newer_id,newer_text=excluded.newer_text,
                   newer_hash=excluded.newer_hash,newer_card=excluded.newer_card,
                   scope=excluded.scope,confirmed_at=excluded.confirmed_at""",
            (older["id"], older_text, older_card, newer["id"], newer_text,
             newer["content_hash"], newer_card, scope, iso(current)),
        )
    return {"status": "confirmed", "older_ref": fragment_ref(older), "newer_ref": fragment_ref(newer)}


def recall_replacements(root, user, *, refs=(), now=None):
    """Keep the old claim historical even if its successor stops being usable."""
    limit = 12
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
            where = f"WHERE r.older_id IN ({slots}) OR r.newer_id IN ({slots})"
            args = (*ids, *ids)
        else:
            where = "WHERE o.id IS NOT NULL OR n.id IS NOT NULL"
        rows = db.execute(
            f"""SELECT r.*,o.tier AS older_tier,o.filename AS older_filename,
                       o.content AS older_content,n.tier,n.filename,n.content,n.content_hash,n.expires_at,
                       EXISTS(SELECT 1 FROM memory_fact_replacements next
                              WHERE next.older_id=r.newer_id AND next.older_text=r.newer_text) AS chained
                FROM memory_fact_replacements r
                LEFT JOIN memory_fragments o ON o.id=r.older_id
                LEFT JOIN memory_fragments n ON n.id=r.newer_id
                {where}
                ORDER BY r.confirmed_at DESC,r.id DESC LIMIT ?""", (*args, limit + 1),
        ).fetchall()
        if not rows:
            return {}
        history = _attach_history(db, root, user)
        current = now or utc_now()
        facts = []
        for row in rows[:limit]:
            old_visible = row["older_content"] is not None and row["older_text"] in row["older_content"]
            new_ref = fragment_ref(row) if row["filename"] is not None else None
            newer_is_valid = (history and new_ref is not None and not row["chained"]
                              and row["content_hash"] == row["newer_hash"] and is_active(row, current)
                              and replacement_evidence(db, row["newer_id"], row["newer_card"]))
            old_evidence_valid = bool(history and replacement_evidence(db, row["older_id"], row["older_card"]))
            facts.append({
                "scope": row["scope"],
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
