"""Freeze the authorized input set, then publish a version bound to that set."""
from __future__ import annotations

import json

from run.memory import classification, clock, rules
from run.memory.store import connection
from run.memory.validation import contains_sensitive_credential
from run.memory.work import digest


class PortraitConflict(rules.MemoryError):
    def __init__(self):
        super().__init__("巡检期间记忆发生变化，请重新更新")


class PortraitPageError(ValueError):
    """A correctable defect in one response, never a storage or authorization error."""

    def __init__(self, stage: str, code: str, message: str):
        super().__init__(message)
        self.stage = stage
        self.code = code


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
    from run.memory.control import retirement_filter
    history, uncertain, _ = _retired_text(db, store.root, store.user, now)
    config = store.config
    excluded = retirement_filter(db)
    rows = db.execute(f"""SELECT f.*, {classification.INDEX_FIELDS} FROM memory_fragments f
        LEFT JOIN memory_index i ON i.fragment_id=f.id WHERE f.paused=0 ORDER BY f.id""")
    fields = ("id", "filename", "tier", "domain", "content", "revision", "tags", "priority", "classification_state")
    return [{**{k: r[k] for k in fields}, "classification_required": r["classification_state"] in classification.REQUIRED}
            for r in rows if r["id"] not in history and r["id"] not in uncertain
            and eligible(config, r, now) and not contains_sensitive_credential(r["content"])
            and not excluded(r)]


def _review_ids(db, rows):
    legacy = db.execute("SELECT value FROM memory_meta WHERE key='portrait_review_ids'").fetchone()
    valid = {r["id"] for r in rows if r["classification_state"] != "protected"}
    return valid.intersection(json.loads(legacy[0])) if legacy else set()


def _current(db, rows):
    prior = db.execute("SELECT value FROM memory_meta WHERE key='portrait_watermark'").fetchone()
    if not prior:
        return False
    if prior[0] == fingerprint(db, rows):
        return True
    # A pre-upgrade publication used the same manifest without the two derived fields.
    legacy = [{k: v for k, v in r.items() if k not in ("classification_state", "classification_required")}
              for r in rows]
    return prior[0] == fingerprint(db, legacy)


def review_mode(store):
    with connection(store.root, store.user) as db:
        rows = snapshot(db, store, clock.current_time())
        if not _current(db, rows):
            return "rebuild"
        required = {r["id"] for r in rows if r["classification_required"]}
        if _review_ids(db, rows) - required:
            return "rebuild"
    if store.important_view(enabled=True, budget=24000)[0]["status"] != "valid":
        return "rebuild"
    return "classification_only" if required else "unchanged"


def classification_status(store):
    with connection(store.root, store.user) as db:
        rows = snapshot(db, store, clock.current_time())
        last = db.execute("SELECT value FROM memory_meta WHERE key='classification_last'").fetchone()
        stats = json.loads(last[0]) if last else {}
        counts = {k: v for k, v in stats.items() if k.startswith("classification_") and type(v) is int}
        return {**counts, "classification_pending": sum(r["classification_required"] for r in rows)}


def freeze(store, *, review=False, classification_only=False):
    with connection(store.root, store.user) as db:
        rows = snapshot(db, store, clock.current_time())
        manifest = fingerprint(db, rows)
        if classification_only:
            if not _current(db, rows):
                raise PortraitConflict()
            rows = [r for r in rows if r["classification_required"]]
        if review:
            retry = classification.pending(db).keys() | _review_ids(db, rows)
            rows.sort(key=lambda row: row["id"] not in retry)
        return rows, manifest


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
        if chunk and (size + cost > budget or len(chunk) >= 40):
            yield chunk
            chunk, size = [], 0
        size += cost
        chunk.append(row)
    if chunk or not rows:
        yield chunk


def review_page(data, page, *, classification_only=False):
    proposals, deferred = data.get("proposals", []), data.get("deferred", [])
    if (data.keys() - {"segments", "proposals", "deferred"} or not isinstance(proposals, list)
            or not isinstance(deferred, list) or not isinstance(data.get("segments", []), list)
            or (classification_only and data.get("segments"))):
        raise PortraitPageError("review_page", "invalid_page_shape", "画像只接受分段和受控提案，补分类不得改写画像")
    allowed = {r["id"]: r for r in page}
    seen = set()
    for item, _ in _validated_proposals(proposals, allowed):
        if item.get("action") == "classify":
            seen.add(item["id"])
        elif classification_only:
            raise PortraitPageError("review_page", "invalid_page_shape", "补分类只允许 classify")
    for item in deferred:
        if (not isinstance(item, dict) or item.keys() != {"id", "revision", "reason"}
                or type(item["id"]) is not int or item["id"] not in allowed or item["id"] in seen
                or not allowed[item["id"]]["classification_required"]
                or type(item["revision"]) is not int or item["revision"] != allowed[item["id"]]["revision"]
                or not isinstance(item["reason"], str) or not item["reason"].strip() or len(item["reason"]) > 160):
            raise PortraitPageError("review_page", "invalid_deferred",
                                    "暂缓分类必须提供本页待办、有效版本和简短原因，且不能重复")
        seen.add(item["id"])
    return proposals, deferred


def _validated_proposals(proposals, allowed):
    """Use the same checks before saving a page and inside the write transaction."""
    from run.memory.catalog import validate_link

    seen = set()
    for index, item in enumerate(proposals):
        if not isinstance(item, dict):
            raise PortraitPageError("review_page", "invalid_page_shape", "维护提案格式无效")
        kind, ident, target = item.get("action"), item.get("id"), item.get("target")
        if type(ident) is not int or ident not in allowed:
            raise PortraitPageError("review_page", "invalid_source_id", "提案来源不属于本页")
        if kind not in ("classify", "link"):
            raise PortraitPageError("review_page", "invalid_action", "后台不得改写原文、撤回、计分或自行晋升")
        fields = {"action", "id", "revision"}
        fields |= {"tags", "importance"} if kind == "classify" else {"target", "target_revision", "kind"}
        if item.keys() - fields:
            raise PortraitPageError("review_page", "invalid_page_shape", "维护提案包含未授权字段")
        valid_revision = type(item.get("revision")) is int and item["revision"] == allowed[ident]["revision"]
        if kind == "link":
            if type(target) is not int or target not in allowed:
                raise PortraitPageError("review_page", "invalid_source_id", "关联目标不属于本页")
            if (not valid_revision or type(item.get("target_revision")) is not int
                    or item["target_revision"] != allowed[target]["revision"]):
                raise PortraitPageError("review_page", "invalid_revision", "关联目标过期")
            try:
                validate_link(ident, target, item.get("kind"))
            except ValueError as exc:
                raise PortraitPageError("review_page", "invalid_link", f"proposals[{index}]：{exc}") from exc
        key = (kind, ident, target)
        if key in seen:
            raise PortraitPageError("review_page", "duplicate_proposal", "重复提案")
        seen.add(key)
        # Stale classification remains a per-item rejection, not a failed publication.
        yield item, valid_revision


def maintain(db, proposals, rows):
    from run.memory.catalog import classify, connect
    allowed = {r["id"]: r for r in rows}
    results = []
    for item, valid_revision in _validated_proposals(proposals, allowed):
        kind, ident = item["action"], item["id"]
        if kind == "classify":
            row = db.execute("SELECT * FROM memory_fragments WHERE id=?", (ident,)).fetchone()
            try:
                if not valid_revision:
                    raise ValueError("分类版本不匹配")
                if not classify(db, row, item.get("tags"), item.get("importance")):
                    results.append({"id": ident, "action": kind, "status": "unchanged"})
                    continue
            except ValueError:
                results.append({"id": ident, "action": kind, "status": "needs_review"})
                continue
        else:
            target = item["target"]
            if not connect(db, ident, target, item.get("kind"), automatic=True):
                results.append({"id": ident, "action": kind, "status": "unchanged"})
                continue
            db.execute("UPDATE memory_fragments SET revision=revision+1 WHERE id=?", (target,))
        db.execute("UPDATE memory_fragments SET revision=revision+1 WHERE id=?", (ident,))
        results.append({"id": ident, "action": kind, "status": "applied"})
    return results


def render_segments(segments, available):
    lines, records, sources = [], [], []
    lookup = {r["id"]: r for r in available}
    for index, item in enumerate(segments, 1):
        if not isinstance(item, dict) or item.keys() != {"text", "sources"} or not isinstance(item.get("text"), str):
            raise PortraitPageError("render_segments", "invalid_segment", "画像段落无效")
        text = item["text"].replace("\r\n", "\n").replace("\r", "\n").strip()
        ids = item.get("sources")
        if not text or not isinstance(ids, list) or not ids:
            raise PortraitPageError("render_segments", "missing_segment_sources",
                                    f"segments[{index - 1}] 需要非空 text 和非空 sources 数组")
        if any(type(n) is not int or n not in lookup for n in ids) or len(ids) != len(set(ids)):
            raise PortraitPageError("render_segments", "invalid_source_id",
                                    f"segments[{index - 1}].sources 只能填写本页授权的整数 ID，不得重复")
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
            raise PortraitConflict()
        db.execute("INSERT OR REPLACE INTO memory_meta VALUES('portrait_progress',?)",
                   (json.dumps({"key": key, "pages": result}, ensure_ascii=False),))
        return result


def finish_review(db, store, before, results, deferred, now):
    after = snapshot(db, store, now)
    report = classification.record(db, before, after, results, deferred, now)
    db.execute("DELETE FROM memory_meta WHERE key IN ('portrait_progress','portrait_review_ids')")
    db.execute("INSERT OR REPLACE INTO memory_meta VALUES('portrait_watermark',?)", (fingerprint(db, after),))
    return report


def apply_classifications(store, manifest, proposals, deferred):
    """Commit metadata and its watermark without touching the portrait or its export."""
    with store._lock, connection(store.root, store.user, write=True) as db:
        now = clock.current_time()
        rows = snapshot(db, store, now)
        if fingerprint(db, rows) != manifest or not _current(db, rows):
            raise PortraitConflict()
        required = [r for r in rows if r["classification_required"]]
        if any(item.get("action") != "classify" for item in proposals):
            raise ValueError("补分类只允许 classify")
        results = maintain(db, proposals, required)
        report = finish_review(db, store, required, results, deferred, now)
        return {**report, "mode": "classification_only", "export": "unchanged",
                "changed": bool(report["classification_applied"])}


def reconcile_proposals(store, rows, proposals, deferred=()):
    """Only apply independent groups still matching the original snapshot. Never publish a stale portrait."""
    with connection(store.root, store.user, write=True) as db:
        now = clock.current_time()
        current = {r["id"]: r for r in snapshot(db, store, now)}
        unchanged = {r["id"] for r in rows if current.get(r["id"]) == r}
        conflicts = {r["id"] for r in rows} - unchanged
        accepted = [p for p in proposals if p["id"] in unchanged
                    and (p.get("action") != "link" or p["target"] in unchanged)]
        results = maintain(db, accepted, rows)
        after = snapshot(db, store, now)
        stats = classification.record(db, rows, after, results, deferred, now, conflicts=conflicts)
        db.execute("DELETE FROM memory_meta WHERE key IN ('portrait_progress','portrait_watermark')")
        return stats
