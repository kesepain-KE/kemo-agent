"""Freeze the authorized input set, then publish a version bound to that set."""
from __future__ import annotations

import json

from run.memory import clock, rules
from run.memory.store import connection
from run.memory.validation import contains_sensitive_credential
from run.memory.work import digest


def permitted(config):
    tiers = (config.get("memory") or {}).get("portrait_sources", list(rules.TEMPORARY_TIERS))
    if not isinstance(tiers, list) or any(t not in rules.TIERS for t in tiers):
        raise rules.MemoryConfigError("memory.portrait_sources 必须为记忆层级数组")
    return frozenset(tiers)


def eligible(config, row, now):
    return (row["tier"] in permitted(config) and clock.is_active(row, now)
            and row["domain"] in rules.memory_domains_for_profile(config)
            and (row["tier"] != "permanent" or row["domain"] == "relation"))


def snapshot(db, store, now):
    from run.memory.catalog import _retired_text
    history, uncertain, _ = _retired_text(db, store.root, store.user, now)
    config = store.config
    rows = db.execute("""SELECT f.*, i.tags, i.priority FROM memory_fragments f
        LEFT JOIN memory_index i ON i.fragment_id=f.id AND i.semantic_hash=f.content_hash
        WHERE f.paused=0 ORDER BY f.id""")
    return [{k: r[k] for k in ("id", "filename", "tier", "domain", "content", "revision", "tags", "priority")}
            for r in rows if r["id"] not in history and r["id"] not in uncertain
            and eligible(config, r, now) and not contains_sensitive_credential(r["content"])]


def freeze(store):
    with connection(store.root, store.user) as db:
        rows = snapshot(db, store, clock.current_time())
        return rows, fingerprint(db, rows)


def fingerprint(db, rows):
    meta = list(map(tuple, db.execute(
        "SELECT key,value FROM memory_meta WHERE key IN ('control_epoch','important_view_revision') ORDER BY key")))
    return digest([meta, rows])


def pages(rows, budget=80000):
    chunk, size = [], 0
    for row in rows:
        cost = len(json.dumps(row, ensure_ascii=False))
        if cost > budget:
            raise ValueError("单个画像来源超过读取预算，请先拆分")
        if chunk and size + cost > budget:
            yield chunk
            chunk, size = [], 0
        size += cost
        chunk.append(row)
    if chunk or not rows:
        yield chunk


def maintain(db, proposals, rows):
    from run.memory.catalog import classify, connect
    allowed = {r["id"]: r for r in rows}
    seen = set()
    results = []
    for item in proposals:
        if not isinstance(item, dict):
            raise ValueError("维护提案格式无效")
        kind = item.get("action")
        ident = item.get("id")
        if (type(ident) is not int or ident not in allowed or type(item.get("revision")) is not int
                or item.get("revision") != allowed[ident]["revision"]):
            raise ValueError("提案引用过期或越界")
        fields = {"action", "id", "revision"}
        fields |= {"tags", "importance"} if kind == "classify" else {"target", "target_revision", "kind"}
        if item.keys() - fields or not isinstance(kind, str) or type(item.get("target", 0)) is not int:
            raise ValueError("维护提案包含未授权字段")
        key = (kind, ident, item.get("target"))
        if key in seen:
            raise ValueError("重复提案")
        seen.add(key)
        row = db.execute("SELECT * FROM memory_fragments WHERE id=?", (ident,)).fetchone()
        if kind == "classify":
            try:
                if not classify(db, row, item.get("tags"), item.get("importance")):
                    results.append({"id": ident, "status": "unchanged"})
                    continue
            except ValueError:
                results.append({"id": ident, "status": "needs_review"})
                continue
        elif kind == "link":
            target = item.get("target")
            if (type(target) is not int or target not in allowed or type(item.get("target_revision")) is not int
                    or item.get("target_revision") != allowed[target]["revision"]):
                raise ValueError("关联目标过期")
            if not connect(db, ident, target, item.get("kind"), automatic=True):
                results.append({"id": ident, "status": "unchanged"})
                continue
            db.execute("UPDATE memory_fragments SET revision=revision+1 WHERE id=?", (target,))
        else:
            raise ValueError("后台不得改写原文、撤回、计分或自行晋升")
        db.execute("UPDATE memory_fragments SET revision=revision+1 WHERE id=?", (ident,))
        results.append({"id": ident, "status": "applied"})
    return results


def render_segments(segments, available):
    lines, records, sources = [], [], []
    lookup = {r["id"]: r for r in available}
    for index, item in enumerate(segments, 1):
        if not isinstance(item, dict) or item.keys() != {"text", "sources"} or not isinstance(item.get("text"), str):
            raise ValueError("画像段落无效")
        text = item["text"].replace("\r\n", "\n").replace("\r", "\n").strip()
        ids = item.get("sources")
        if (not text or not isinstance(ids, list) or not ids
                or any(type(n) is not int or n not in lookup for n in ids) or len(ids) != len(set(ids))):
            raise ValueError("画像段落缺少授权来源")
        tag = f"M{index}"
        line = f"[{tag}] {text}"
        lines.append(line)
        records.append({"id": tag, "sources": sorted(set(ids)), "length": len(line)})
        for n in ids:
            sources.append({"tier": lookup[n]["tier"], "filename": lookup[n]["filename"]})
    return "\n\n".join(lines), records, sources


def memory_tail(store, budget):
    if budget <= 0 or not store.database_path().is_file():
        return {}
    status, _, text = store.important_view(enabled=True, budget=budget)
    if not text or not status.get("segments"):
        return {}
    return {"memory_version": status["revision"], "invalid_memory": status["invalid_memory"]}


def page_validity(status, publication, invalid):
    segments = json.loads(publication["segments"])
    if segments:
        status.update(revision=publication["revision"], segments=segments, invalid_memory=[
            item["id"] for item in segments if invalid.intersection(item["sources"])])


def portrait_progress(store, key, *, result=None, manifest=None):
    """Only completed bounded pages, scoped to this exact source set and budget."""
    with connection(store.root, store.user, write=result is not None) as db:
        if result is None:
            row = db.execute("SELECT value FROM memory_meta WHERE key='portrait_progress'").fetchone()
            data = json.loads(row[0]) if row else {}
            return data.get("pages", []) if data.get("key") == key else []
        if fingerprint(db, snapshot(db, store, clock.current_time())) != manifest:
            raise ValueError("巡检期间记忆发生变化，请重新更新")
        db.execute("INSERT OR REPLACE INTO memory_meta VALUES('portrait_progress',?)",
                   (json.dumps({"key": key, "pages": result}, ensure_ascii=False),))
        return result


def reconcile_proposals(store, rows, proposals):
    """Only apply independent groups still matching the original snapshot. Never publish a stale portrait."""
    with connection(store.root, store.user, write=True) as db:
        current = {r["id"]: r for r in snapshot(db, store, clock.current_time())}
        unchanged = {r["id"] for r in rows if current.get(r["id"]) == r}
        accepted, retry = [], []
        for p in proposals:
            if not isinstance(p, dict) or type(p.get("id")) is not int:
                continue
            if p["id"] not in unchanged or (p.get("action") == "link" and
                    (type(p.get("target")) is not int or p["target"] not in unchanged)):
                retry.append(p["id"])
            else:
                accepted.append(p)
        results = maintain(db, accepted, rows)
        retry.extend(r["id"] for r in results if r["status"] == "needs_review")
        db.execute("INSERT OR REPLACE INTO memory_meta VALUES('portrait_review_ids',?)",
                   (json.dumps(sorted(set(retry))),))
        db.execute("DELETE FROM memory_meta WHERE key IN ('portrait_progress','portrait_watermark')")
