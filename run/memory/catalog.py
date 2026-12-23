"""Profile-local classification, one-source replacement semantics and stable pages."""
from __future__ import annotations

import json
import unicodedata
from hashlib import sha256

from run.memory import classification, clock, rules
from run.memory.replacements import fragment_ref
from run.memory.sources import _attach_history, replacement_evidence
from run.memory.store import connection
from run.memory.validation import MemoryInputError, contains_sensitive_credential, token_overlap, _tokens
from run.memory.work import digest


LEVELS = ("low", "medium", "high")
TRUST = ("uncertain", "supported", "confirmed")
VALID = ("expired", "historical", "needs_review", "active")
EDGES = ("related", "supplements", "supersedes")
SORT = ("relevance", "importance", "weight", "confidence", "validity", "created_at",
        "updated_at", "confirmed_at", "expires_at", "tag_match")


def tags_for(values):
    if not isinstance(values, list) or any(not isinstance(t, str) for t in values):
        raise MemoryInputError("标签必须是字符串数组")
    tags = list(dict.fromkeys(" ".join(unicodedata.normalize("NFKC", t).casefold().split()) for t in values))
    if any(not t or len(t) > 48 or contains_sensitive_credential(t) for t in tags):
        raise MemoryInputError("标签为空、过长或包含敏感凭据")
    return tags


def classify(db, row, tags, priority, *, manual=False):
    tags = tags_for(tags)
    if not 6 <= len(tags) <= 9 or priority not in LEVELS:
        raise ValueError("须提供 6～9 个不同的有效标签及合法重要度")
    if not manual:
        existing = db.execute("SELECT * FROM memory_index WHERE fragment_id=?", (row["id"],)).fetchone()
        if existing and existing["pinned"]:
            raise ValueError("人工分类不得被后台覆盖")
        if (existing and existing["semantic_hash"] == row["content_hash"]
                and existing["priority"] == priority and json.loads(existing["tags"]) == tags):
            return False
    db.execute("""INSERT INTO memory_index(fragment_id,tags,priority,semantic_hash,pinned)
        VALUES(?,?,?,?,?) ON CONFLICT(fragment_id) DO UPDATE SET
        tags=excluded.tags, semantic_hash=excluded.semantic_hash,
        priority=CASE WHEN pinned AND NOT excluded.pinned THEN priority ELSE excluded.priority END,
        pinned=max(pinned,excluded.pinned)""",
        (row["id"], json.dumps(tags, ensure_ascii=False), priority, row["content_hash"], int(manual)))
    return True


def merge_index(db, retained, hashed, duplicate):
    """Preserve pinned metadata and combine valid automatic tags without inventing new ones."""
    other = db.execute("SELECT * FROM memory_index WHERE fragment_id=? AND semantic_hash=?",
                       (duplicate["id"], duplicate["content_hash"])).fetchone()
    if not other:
        return
    keep = db.execute("SELECT * FROM memory_index WHERE fragment_id=?", (retained,)).fetchone()
    if keep and keep["pinned"]:
        return
    if not keep or keep["semantic_hash"] != hashed or other["pinned"]:
        db.execute("INSERT OR REPLACE INTO memory_index VALUES(?,?,?,?,?,?)",
                   (retained, other["tags"], other["priority"], other["trust"], hashed, other["pinned"]))
        return
    tags = tags_for(json.loads(keep["tags"]) + json.loads(other["tags"]))[:9]
    priority = max((keep["priority"], other["priority"]), key=LEVELS.index)
    db.execute("UPDATE memory_index SET tags=?, priority=? WHERE fragment_id=?",
               (json.dumps(tags, ensure_ascii=False), priority, retained))


def validate_link(a, b, kind):
    if a == b or kind not in ("related", "supplements"):
        raise ValueError("只能在两条不同记忆间建立 related 或 supplements 关联，不能用关联登记事实替代")


def connect(db, a, b, kind, *, automatic=False):
    validate_link(a, b, kind)
    return _store_link(db, a, b, kind, automatic=automatic)


def _store_link(db, a, b, kind, *, automatic):
    if kind == "related":
        a, b = sorted((a, b))
    edge = (a, b, kind)
    created = db.execute("INSERT OR IGNORE INTO memory_links VALUES(?,?,?)", edge).rowcount
    # An automatic suggestion is never proof that an existing edge belongs to it.
    if automatic and created:
        db.execute("INSERT INTO memory_auto_links VALUES(?,?,?)", edge)
    elif not automatic:
        db.execute("DELETE FROM memory_auto_links WHERE origin=? AND target=? AND kind=?", edge)
    return bool(created)


def transfer_links(db, old, retained, *, exact):
    """Rebind existing edges only; the merge transaction owns both endpoints."""
    edges = db.execute("""SELECT l.origin,l.target,l.kind,x.origin IS NOT NULL AS automatic
        FROM memory_links l LEFT JOIN memory_auto_links x USING(origin,target,kind)
        WHERE l.origin=? OR l.target=?""", (old, old)).fetchall()
    for edge in edges:
        a, b, kind = edge["origin"], edge["target"], edge["kind"]
        other = b if a == old else a
        if other == retained:
            continue
        a, b = (retained, b) if a == old else (a, retained)
        # Only identical fragments can inherit a legacy automatic edge. This
        # neither establishes a new fact replacement nor changes manual ownership.
        if not (exact and edge["automatic"] and kind == "supersedes"):
            validate_link(a, b, kind)
        _store_link(db, a, b, kind, automatic=edge["automatic"])
        db.execute("UPDATE memory_fragments SET revision=revision+1 WHERE id=?", (other,))


def unlink_automatic(db, a, b, kind):
    if kind == "related":
        a, b = sorted((a, b))
    removed = db.execute("""DELETE FROM memory_links WHERE origin=? AND target=? AND kind=?
        AND (origin,target,kind) IN (SELECT origin,target,kind FROM memory_auto_links)""", (a, b, kind))
    if not removed.rowcount:
        raise ValueError("只允许撤销已登记的自动关联")


def _id(value):
    value = str(value).removeprefix("f")
    if not value.isdecimal() or len(value) > 18:
        raise MemoryInputError("记忆 id 无效")
    return int(value)


def update_catalog(root, user, *, id, revision, action, tags=None, importance=None,
                   target=None, kind="related", target_revision=None):
    with connection(root, user, write=True) as db:
        def checked(ident, rev):
            row = db.execute("SELECT * FROM memory_fragments WHERE id=?", (_id(ident),)).fetchone()
            if not row or type(rev) is not int or row["revision"] != rev:
                raise ValueError("记忆已变化，请刷新重试")
            return row
        row = checked(id, revision)
        if action in {"pause", "resume"}:
            db.execute("UPDATE memory_fragments SET paused=? WHERE id=?", (int(action == "pause"), row["id"]))
            db.execute("""INSERT INTO memory_meta VALUES('control_epoch','1')
                       ON CONFLICT(key) DO UPDATE SET value=value+1""")
        elif not clock.is_active(row, clock.current_time()):
            raise ValueError("记忆已停用或过期")
        elif action == "importance":
            if importance not in LEVELS:
                raise ValueError("重要度无效")
            db.execute("""INSERT INTO memory_index(fragment_id,priority,semantic_hash,pinned)
                          VALUES(?,?,?,1) ON CONFLICT(fragment_id) DO UPDATE SET
                          tags=CASE WHEN semantic_hash=excluded.semantic_hash THEN tags ELSE '[]' END,
                          priority=excluded.priority,semantic_hash=excluded.semantic_hash,pinned=1""",
                       (row["id"], importance, row["content_hash"]))
        elif action == "classify":
            classify(db, row, tags, importance, manual=True)
        elif action in {"link", "unlink"}:
            other = checked(target, target_revision)
            if not clock.is_active(other, clock.current_time()):
                raise ValueError("目标已停用或过期")
            if action == "link":
                connect(db, row["id"], other["id"], kind)
            else:
                if kind not in ("related", "supplements"):
                    raise ValueError("替代关系不可作为普通关联删除")
                a, b = row["id"], other["id"]
                if kind == "related":
                    a, b = sorted((a, b))
                db.execute("DELETE FROM memory_links WHERE origin=? AND target=? AND kind=?", (a, b, kind))
            db.execute("UPDATE memory_fragments SET revision=revision+1 WHERE id=?", (other["id"],))
        else:
            raise ValueError("不支持的记忆操作")
        db.execute("UPDATE memory_fragments SET revision=revision+1 WHERE id=?", (row["id"],))
        if action in {"importance", "classify"}:
            classification.discard(db, {row["id"]})
    return {"status": "applied", "revision": revision + 1}


def _retired_text(db, root, user, at):
    """Retire only the affected clause, even when a successor is no longer available."""
    history = {}
    uncertain = {}
    edges = []
    changes = db.execute("""SELECT r.*,f.content_hash,f.expires_at,f.paused
              FROM memory_fact_replacements r LEFT JOIN memory_fragments f ON r.newer_id=f.id""").fetchall()
    attached = bool(changes) and _attach_history(db, root, user)
    for r in changes:
        when = clock.parse_time(r["confirmed_at"])
        if when and when > at:
            continue
        history.setdefault(r["older_id"], []).append(r["older_text"])
        if (attached and r["content_hash"] == r["newer_hash"] and clock.is_active(r, at)
                and replacement_evidence(db, r["older_id"], r["older_card"])
                and replacement_evidence(db, r["newer_id"], r["newer_card"])):
            edges.append((r["newer_id"], r["older_id"], "supersedes"))
        else:
            uncertain.setdefault(r["newer_id"], []).append(r["newer_text"])
    return history, uncertain, edges


def _selection(values, allowed):
    if values is None:
        return set(allowed)
    if not isinstance(values, list) or any(not isinstance(v, str) or v not in allowed for v in values):
        raise MemoryInputError("筛选条件包含未知选项")
    return set(values)


def _page_snapshot(filters, items):
    """Hash the same JSON as digest([filters, items]) without two full-size buffers."""
    if len(items) <= 100:
        return digest([filters, items])
    state = sha256(f'["{filters}", ['.encode())
    for start in range(0, len(items), 100):
        if start:
            state.update(b", ")
        block = json.dumps(items[start:start + 100], ensure_ascii=False, sort_keys=True, default=str)
        state.update(block[1:-1].encode())
    state.update(b"]]")
    return state.hexdigest()


def query_memory(root, user, *, action="query", query="", tiers=None, domains=None, tags=None,
                 tag_mode="any", validity=None, importance=None, confidence=None,
                 sort=None, cursor="", limit=20, as_of=None, id=None, depth=1, kinds=None):
    if action not in {"query", "neighbors"} or tag_mode not in {"any", "all"}:
        raise MemoryInputError("查询动作或标签模式无效")
    if not isinstance(query, str) or type(limit) is not int or not 1 <= limit <= 500:
        raise MemoryInputError("查询文本或条数无效")
    want = _selection(validity if validity is not None else ["active"], VALID)
    layers, groups = _selection(tiers, rules.TIERS), _selection(domains, rules.MEMORY_DOMAINS)
    priorities, trust = _selection(importance, LEVELS), _selection(confidence, TRUST)
    selected, terms = set(tags_for(tags or [])), _tokens(query)
    allowed = _selection(kinds, EDGES)
    at = clock.parse_time(as_of) if as_of else clock.current_time()
    if not at or at > clock.current_time():
        raise MemoryInputError("查询时间无效")
    filters = digest([user, action, query, tiers, domains, tags, tag_mode, validity, importance,
                      confidence, sort, as_of, id, depth, kinds])
    with connection(root, user) as db:
        old, uncertain, edges = _retired_text(db, root, user, at)
        if action == "neighbors":
            edges.extend(tuple(r) for r in db.execute("SELECT * FROM memory_links"))
        rows = db.execute("""SELECT f.id,f.tier,f.domain,f.filename,f.content,f.created_at,f.content_updated_at,
            f.expires_at,f.last_weight_date,f.weight,f.revision,i.tags,i.priority,
            EXISTS(SELECT 1 FROM memory_weight_events w WHERE w.fragment_id=f.id AND w.source='user') AS weighted,
            (SELECT max(evidence_day) FROM memory_consumed WHERE fragment_id=f.id) AS confirmed_at,
            EXISTS(SELECT 1 FROM memory_source_cards s WHERE s.fragment_id=f.id AND raw_kind='user_text') AS sourced
            FROM memory_fragments f LEFT JOIN memory_index i ON f.id=i.fragment_id
              AND f.content_hash=i.semantic_hash WHERE NOT f.paused ORDER BY f.id""")
        matches = {}
        for row in rows:
            key = row["id"]
            if row["tier"] not in layers or row["domain"] not in groups or (clock.parse_time(row["created_at"]) or at) > at:
                continue
            if as_of and (clock.parse_time(row["content_updated_at"]) or at) > at:
                continue  # The pre-edit body is not available; never back-date the new text.
            body = row["content"]
            history = [t for t in old.get(key, []) if t and t in body]
            disputed = [t for t in uncertain.get(key, []) if t and t in body]
            category = "active" if clock.is_active(row, at) else "expired"
            for label, texts in (("historical", history), ("needs_review", disputed)):
                if texts and label in want and category != "expired":
                    category = label
                else:
                    for text in texts:
                        body = body.replace(text, "")
            if category not in want or not body.strip(" ，。；;：\n"):
                continue
            labels = json.loads(row["tags"] or "[]") if body == row["content"] else []
            hits = selected.intersection(labels)
            if selected and (not hits or (tag_mode == "all" and hits != selected)):
                continue
            priority = row["priority"] or ("high" if row["tier"] == "permanent" else "medium")
            certainty = "uncertain" if disputed or not row["sourced"] else (
                "confirmed" if row["last_weight_date"] or row["weighted"] else "supported")
            if priority not in priorities or certainty not in trust:
                continue
            overlap = set()
            if query:
                text = " ".join([row["filename"], body, *labels])
                overlap = token_overlap(terms, text)
                if not overlap and query.casefold() not in text.casefold():
                    continue
            matches[key] = {"id": f"f{key}", "memory_ref": fragment_ref(row), "revision": row["revision"],
                            "tier": row["tier"], "domain": row["domain"], "tags": labels,
                            "validity": category, "confidence": certainty, "importance": priority,
                            "weight": None if row["tier"] == "permanent" else row["weight"],
                            "created_at": row["created_at"], "updated_at": row["content_updated_at"],
                            "confirmed_at": row["confirmed_at"], "expires_at": row["expires_at"],
                            "relevance": len(overlap), "tag_match": len(hits), "snippet": body[:240],
                            "truncated": len(body) > 240, "matched": sorted(hits | overlap)[:12]}
    if action == "neighbors":
        if type(depth) is not int or not 1 <= depth <= 2:
            raise MemoryInputError("关联深度仅支持 1～2")
        start = _id(id)
        visited = {start}
        frontier = [start] if start in matches else []
        found = {}
        for hop in range(depth):
            next_page = []
            for a, b, kind in sorted(edges):
                if kind not in allowed or (a not in frontier and b not in frontier):
                    continue
                target = b if a in frontier else a
                if target not in matches or target in visited or len(found) >= 30:
                    continue
                visited.add(target)
                next_page.append(target)
                found[target] = {**matches[target], "kind": kind, "depth": hop + 1,
                                 "from": f"f{a}", "to": f"f{b}"}
            frontier = next_page
        matches = found
    items = list(matches.values())
    order = sort or [{"field": "relevance", "order": "desc"}]
    if not isinstance(order, list) or len(order) > len(SORT):
        raise MemoryInputError("排序参数无效")
    for spec in reversed(order):
        if not isinstance(spec, dict) or spec.get("field") not in SORT or spec.get("order") not in ("asc", "desc"):
            raise MemoryInputError("不支持的排序字段或方向")
        field = spec["field"]
        enum = {"importance": LEVELS, "confidence": TRUST, "validity": VALID}.get(field)
        values = [x for x in items if x[field] is not None]
        values.sort(key=lambda x: enum.index(x[field]) if enum else x[field], reverse=spec["order"] == "desc")
        items = values + [x for x in items if x[field] is None]
    end = min(limit, 30 if action == "neighbors" else 100)
    snapshot = _page_snapshot(filters, items) if cursor or end < len(items) else ""
    offset = 0
    if cursor:
        token, _, number = str(cursor).partition(":")
        if (not number.isascii() or not number.isdecimal() or number.startswith("0")
                or len(number) > 10 or int(number) >= len(items) or token != digest([snapshot, int(number)])):
            raise MemoryInputError("查询快照已变化，请从第一页重取")
        offset = int(number)
    end += offset
    return {"ok": True, "action": action, "matches": items[offset:end], "total": len(items),
            "next_cursor": f"{digest([snapshot, end])}:{end}" if end < len(items) else None, "truncated": end < len(items)}


def management_items(root, user):
    return list(iter_management_items(root, user))


def iter_management_items(root, user):
    """Owner-only list: paused records retain a handle, not a preview."""
    from run.memory.sqlite_support import entry_from_row
    now = clock.current_time()
    with connection(root, user) as db:
        rows = db.execute(f"""SELECT f.*,{classification.INDEX_FIELDS} FROM memory_fragments f
            LEFT JOIN memory_index i ON i.fragment_id=f.id
            ORDER BY f.content_updated_at DESC, f.id""")
        for r in rows:
            if r["paused"] or clock.is_active(r, now):
                yield {**entry_from_row(r, snapshot=True), "paused": bool(r["paused"]),
                       "classification_state": "paused" if r["paused"] else r["classification_state"],
                       "content": "" if r["paused"] else r["content"],
                       "tags": [] if r["paused"] else json.loads(r["tags"] or "[]"),
                       "importance": r["priority"] or ("high" if r["tier"] == "permanent" else "medium")}
