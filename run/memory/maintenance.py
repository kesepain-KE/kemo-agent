"""Bounded semantic maintenance. Inference happens outside SQLite; the host owns every write."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import json
import re

from run.memory import classification, clock, rules
from run.memory.catalog import classify, connect, unlink_automatic
from run.memory.control import retirement_filter
from run.memory.portrait import eligible
from run.memory.restructure import restructure, sentences
from run.memory.sources import awaiting_evidence
from run.memory.store import connection
from run.memory.validation import contains_sensitive_credential
from run.memory.work import digest


_MAX_ROWS = 20
_MAX_CHARS = 24000
_MAX_PROPOSALS = 40
_FIELDS = {
    "merge": {"target"}, "archive": {"target"}, "compact": set(), "split": {"cuts"},
    "classify": {"tags", "importance"}, "link": {"target", "kind"}, "unlink": {"target", "kind"},
}
_STRUCTURAL = {"merge", "archive", "compact", "split"}


@dataclass
class ReviewBatch:
    sources: list[dict]
    signatures: dict[int, str]
    pairs: set[tuple[int, int]]
    more: bool

    def request(self):
        return {"trigger": "fragment_maintenance", "sources": self.sources,
                "merge_pairs": sorted(self.pairs), "max_proposals": _MAX_PROPOSALS}


def _signature(row):
    return digest([row[k] for k in ("id", "revision", "content_hash", "tier", "domain", "expires_at",
                                    "filename", "tags", "priority", "protected")])


def maintenance_sources(db, store, now, ids=None, *, online=False):
    """Cron uses temporary sources only; online references are scoped by operation in _refs."""
    if online and not ids:
        return {}
    domains = rules.memory_domains_for_profile(store.config)
    waiting = awaiting_evidence(db, store)
    excluded = retirement_filter(db)
    condition = "" if online else " AND f.tier!='permanent'"
    if ids is not None:
        condition += " AND f.id IN (" + ",".join("?" for _ in ids) + ")"
    query = f"""SELECT f.*,{classification.INDEX_FIELDS},m.signature,
        (EXISTS(SELECT 1 FROM memory_index p WHERE p.fragment_id=f.id AND p.pinned)
        OR EXISTS(SELECT 1 FROM memory_links l LEFT JOIN memory_auto_links a
            USING(origin,target,kind) WHERE (l.origin=f.id OR l.target=f.id) AND a.origin IS NULL)) AS protected
        FROM memory_fragments f
        LEFT JOIN memory_index i ON i.fragment_id=f.id
        LEFT JOIN memory_maintenance m ON m.fragment_id=f.id
        WHERE f.paused=0
        AND NOT EXISTS(SELECT 1 FROM memory_fact_replacements r WHERE r.older_id=f.id OR r.newer_id=f.id)"""
    return {r["id"]: r for r in db.execute(query + condition + " ORDER BY f.id", tuple(ids or ()))
            if r["id"] not in waiting and (
                (r["domain"] in domains and clock.is_active(r, now)) if online else
                eligible(store.config, r, now))
            and not any(contains_sensitive_credential(r[k] or "") for k in ("content", "filename", "tags"))
            and not excluded(r)}


def _terms(row):
    text = row["content"].casefold()
    words = set(re.findall(r"[a-z][a-z0-9_./-]{2,}", text))
    for block in re.findall(r"[一-鿿]{2,}", text):
        words.update(block[i:i + 2] for i in range(len(block) - 1))
    return words


def _public(row):
    return {
        "id": row["id"], "filename": row["filename"], "tier": row["tier"], "domain": row["domain"],
        "sentences": sentences(row["content"]), "tags": json.loads(row["tags"] or "[]"),
        "importance": row["priority"], "protected": bool(row["protected"]),
        "classification_state": row["classification_state"],
        "classification_required": row["classification_state"] in classification.REQUIRED,
        "expires_at": row["expires_at"],
    }


def prepare_maintenance(store):
    """One incremental page per slot. No persistent prompt, no quadratic all-pairs comparison."""
    with connection(store.root, store.user) as db:
        rows = maintenance_sources(db, store, clock.current_time())
        dirty = [n for n, r in rows.items() if r["signature"] != _signature(r)]
        if not dirty:
            return None
        automatic = [tuple(r) for r in db.execute("SELECT * FROM memory_auto_links")
                     if r["origin"] in rows and r["target"] in rows]
    terms = {n: _terms(r) for n, r in rows.items()}
    postings = defaultdict(list)
    by_tag = defaultdict(list)
    neighbors = defaultdict(set)
    for a, b, _ in automatic:
        neighbors[a].add(b)
        neighbors[b].add(a)
    for n, words in terms.items():
        for tag in json.loads(rows[n]["tags"] or "[]"):
            by_tag[tag].append(n)
        for word in words:
            postings[word].append(n)

    selected, pairs = {}, set()
    budget = _MAX_CHARS
    more = False
    for n in dirty:
        row = rows[n]
        hits = Counter(b for word in terms[n] if len(postings[word]) <= 80
                       for b in postings[word] if b != n)
        # Tags can retrieve a neighbor for review, but cannot authorize a body merge on their own.
        tagged = Counter(b for tag in json.loads(row["tags"] or "[]") if len(by_tag[tag]) <= 80
                         for b in by_tag[tag] if b != n)
        related = []
        for b, count in sorted(hits.items(), key=lambda item: (-item[1], item[0]))[:5]:
            other = rows[b]
            if count < 2 or count * 3 < min(len(terms[n]), len(terms[b])):
                continue
            related.append(b)
            if (row["domain"] != "state" and row["content_hash"] != other["content_hash"]
                    and row["tier"] == other["tier"] and row["domain"] == other["domain"]
                    and not row["protected"] and not other["protected"]):
                pairs.add(tuple(sorted((n, b))))
        related.extend(b for b, hits in tagged.most_common(3) if hits >= 2)
        candidates = list(dict.fromkeys([n, *related, *sorted(neighbors[n])[:4]]))
        if len(candidates) == 1:
            if row["domain"] == "state":
                if row["classification_state"] not in classification.REQUIRED:
                    continue
            elif row["protected"] or (len(sentences(row["content"])) < 2 and
                                      (row["tags"] or len(row["content"]) < 12)):
                continue
        for key in candidates:
            if key in selected:
                continue
            entry = _public(rows[key])
            size = len(json.dumps(entry, ensure_ascii=False))
            if size > budget or len(selected) >= _MAX_ROWS:
                more = True
                break
            selected[key] = entry
            budget -= size
        if more:
            break
    if not selected:
        return None
    for a, b, kind in automatic:
        if a in selected and b in selected:
            link = {"target": b, "kind": kind}
            cost = len(json.dumps(link)) + 20
            if cost <= budget:
                selected[a].setdefault("auto_links", []).append(link)
                budget -= cost
    return ReviewBatch(list(selected.values()), {n: _signature(rows[n]) for n in selected},
                       {(a, b) for a, b in pairs if a in selected and b in selected}, more)


def validate_proposal(item, batch, current, used, rewritten, metadata):
    if not isinstance(item, dict) or not isinstance(item.get("action"), str):
        raise ValueError("无效操作")
    action = item["action"]
    if action not in _FIELDS or item.keys() != {"action", "id"} | _FIELDS[action]:
        raise ValueError("未授权操作或字段")
    targets = [item["target"]] if "target" in item else []
    if action == "merge" and isinstance(item["target"], list):
        targets = item["target"]
        if not 1 <= len(targets) <= 5:
            raise ValueError("一次合并只接受 1～5 个目标")
    ids = [item["id"], *targets]
    unavailable = used if action in _STRUCTURAL else rewritten
    if (any(type(n) is not int or n not in current or n in unavailable
            or (batch is not None and n not in batch.signatures) for n in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("来源过期、重复或超出本批范围")
    if action in _STRUCTURAL:
        if any(current[n]["protected"] for n in ids):
            raise ValueError("人工索引或关联受保护")
        if any(current[n]["domain"] == "state" for n in ids):
            raise ValueError("近期状态不能参与结构重组")
        if batch is not None and any(tuple(sorted((ids[0], n))) not in batch.pairs for n in targets):
            raise ValueError("未经本地召回的合并对")
    else:
        if action == "classify":
            key = ("classify", ids[0])
        else:
            if item["kind"] not in ("related", "supplements"):
                raise ValueError("关联类型不合法")
            key = (item["kind"], *(sorted(ids) if item["kind"] == "related" else ids))
        if key in metadata:
            raise ValueError("同一目标存在多项冲突操作")
        metadata.add(key)
    return action, ids


def apply_proposal(db, item, action, rows, now):
    primary = rows[0]
    if action in _STRUCTURAL:
        return restructure(db, action, rows, now, cuts=item.get("cuts"))
    if action == "classify":
        if not classify(db, primary, item["tags"], item["importance"]):
            return []
    elif action == "link":
        if not connect(db, primary["id"], rows[1]["id"], item["kind"], automatic=True):
            return []
    else:
        unlink_automatic(db, primary["id"], rows[1]["id"], item["kind"])
    db.executemany("UPDATE memory_fragments SET revision=revision+1 WHERE id=?", [(r["id"],) for r in rows])
    return [r["id"] for r in rows]


class MaintenanceCancelled(Exception):
    pass


def apply_maintenance(store, batch, data, cancelled=lambda: False):
    if (not isinstance(data, dict) or data.keys() != {"proposals"}
            or not isinstance(data["proposals"], list) or len(data["proposals"]) > _MAX_PROPOSALS):
        raise ValueError("整理结果必须为有界 proposals 数组")
    counts = Counter()
    classified = set()
    with connection(store.root, store.user, write=True) as db:
        now = clock.current_time()
        current = maintenance_sources(db, store, now, batch.signatures)
        valid = {n: row for n, row in current.items() if _signature(row) == batch.signatures[n]}
        counts["stale"] = len(batch.signatures) - len(valid)
        reviewed = set(valid)
        used, rewritten, metadata = set(), set(), set()
        for item in data["proposals"]:
            if cancelled():
                raise MaintenanceCancelled
            db.execute("SAVEPOINT proposal")
            try:
                action, ids = validate_proposal(item, batch, valid, used, rewritten, metadata)
                targets = apply_proposal(db, item, action, [valid[n] for n in ids], now)
            except (rules.MemoryError, ValueError):
                db.execute("ROLLBACK TO proposal")
                counts["rejected"] += 1
            else:
                if targets:
                    counts[action] += len(ids) - 1 if action == "merge" else 1
                    if action in _STRUCTURAL:
                        rewritten.update(ids)
                    elif action == "classify":
                        classified.update(ids)
                    used.update(ids)
                    reviewed.update(targets)
            finally:
                db.execute("RELEASE proposal")
        if cancelled():
            raise MaintenanceCancelled
        # Record only the revisions actually reviewed, never an unrelated row edited mid-flight.
        if reviewed:
            after = maintenance_sources(db, store, now, reviewed)
            db.executemany("INSERT OR REPLACE INTO memory_maintenance VALUES(?,?)",
                           [(n, _signature(row)) for n, row in after.items()])
        if classified or rewritten:
            classification.discard(db, classified | rewritten)
        if used:
            db.execute("DELETE FROM memory_meta WHERE key IN ('portrait_progress','portrait_watermark')")
    return {**counts, "reviewed": len(valid), "more": batch.more, "data_changed": bool(used)}
