"""Short, profile-local maintenance transactions for the main conversation tool."""
from __future__ import annotations

import json
import time
import unicodedata

from run.memory import classification, clock, rules
from run.memory.control import matches_snapshot, record_withdrawal, retired
from run.memory.defrag import (
    DefragBusyError, archive_before, memory_writer_lease, publish_archives,
)
from run.memory.generated_skills import transfer_sources
from run.memory.maintenance import apply_proposal, maintenance_sources, validate_proposal
from run.memory.replacements import fragment_ref
from run.memory.sqlite_important import mark_important_source
from run.memory.store import connection
from run.memory.validation import MemoryInputError, contains_sensitive_credential, normalize_memory_filename


MEMORY_WRITE_ACTIONS = frozenset({"add", "edit", "delete", "forget", "maintain"})
MEMORY_WRITE_TOOLS = frozenset({
    "memory_add", "memory_update", "memory_archive", "memory_forget", "memory_maintain",
})


def memory_snapshots(records, arguments):
    """Use actual read receipts, never the database's version at tool execution as a read token."""
    wanted = set()
    filename = arguments.get("filename")
    if isinstance(filename, str) and filename.strip():
        try:
            wanted.add(f"{arguments.get('tier')}:{normalize_memory_filename(filename)}".casefold())
        except rules.MemoryError:
            pass  # Invalid names belong in the tool's error receipt, not the host loop.
    memory_ref = arguments.get("memory_ref")
    if isinstance(memory_ref, str) and memory_ref.strip():
        try:
            tier, name = _reference(memory_ref)
        except (rules.MemoryError, ValueError):
            pass
        else:
            wanted.add(f"{tier}:{name}".casefold())
    changes = arguments.get("changes")
    for change in changes if isinstance(changes, list) and len(changes) <= 20 else []:
        if isinstance(change, dict):
            targets = change.get("targets")
            for ref in [change.get("memory_ref"), *(targets[:5] if isinstance(targets, list) else [])]:
                try:
                    tier, name = _reference(ref)
                except (rules.MemoryError, ValueError):
                    continue
                wanted.add(f"{tier}:{name}")
    snapshots = {}
    for call in reversed(records):
        if not wanted:
            break
        if call.get("name") not in {
            "memory_manage", "memory_search", "memory_get", "memory_list",
        }:
            continue
        payload = call.get("result")
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            continue
        result = payload.get("result")
        if not isinstance(result, dict):
            continue
        search_many = (
            result.get("action") == "search_many"
            or (
                result.get("operation") == "memory_search"
                and isinstance(result.get("results"), list)
            )
        )
        groups = result.get("results", []) if search_many else [result]
        for group in groups:
            if not isinstance(group, dict):
                continue
            items = group.get("entries") or group.get("matches") or [group]
            for item in items:
                ref = item.get("memory_ref", "").casefold()
                if ref in wanted and item.get("id") and type(item.get("revision")) is int:
                    snapshots[ref] = [item["id"], item["revision"]]
                    wanted.remove(ref)
    return snapshots


def expected_snapshot(ref, snapshots, ident=None, revision=None):
    observed = snapshots.get(ref.casefold())
    if ident is not None or revision is not None:
        if not ident or type(revision) is not int or (observed and list(observed) != [ident, revision]):
            raise MemoryInputError("id、revision 必须来自同一条最新读取回执，请重新查询")
        return ident, revision
    return (observed[0], observed[1]) if observed else None


def exact_memory_filename(name: str) -> str:
    if not isinstance(name, str):
        raise MemoryInputError("需要精确文件名")
    normalized = normalize_memory_filename(name)
    # Do not silently truncate or strip wildcards/path separators into another valid name.
    if unicodedata.normalize("NFKC", name).strip().casefold() not in (
            normalized.casefold(), normalized[:-3].casefold()):
        raise MemoryInputError("需要精确文件名，不支持路径、截断或通配符")
    return normalized


def _reference(value):
    if not isinstance(value, str):
        raise ValueError("需要精确的 memory_ref")
    tier, _, name = value.partition(":")
    if tier not in rules.TIERS:
        raise ValueError("需要具体碎片层级，热画像不参与整理")
    return tier, exact_memory_filename(name).casefold()


def _refs(change):
    if not isinstance(change, dict) or not isinstance(change.get("op"), str):
        raise ValueError("需要指定整理操作 op")
    extras = {"op", "memory_ref", "id", "revision"}
    if change["op"] == "repair":
        extras.add("new_filename")
    else:
        extras.update(("targets", "cuts", "tags", "importance", "kind"))
    if change.keys() - extras:
        raise ValueError("不支持的整理字段")
    count = {"merge": 5, "link": 1, "unlink": 1}.get(change["op"])
    targets = change.get("targets", [])
    if count:
        if not isinstance(targets, list) or not 1 <= len(targets) <= count:
            raise ValueError(f"该操作需要 1～{count} 个目标引用 targets")
    elif "targets" in change:
        raise ValueError("该操作不需要 targets")
    refs = [_reference(ref) for ref in [change.get("memory_ref"), *targets]]
    if change["op"] == "repair" and any(tier == "permanent" for tier, _ in refs):
        raise ValueError("永久层不支持自动修复标题，请读取版本后使用 edit")
    return refs


def _previous_archive(db, ref, change, snapshots):
    tier, name = ref
    if db.execute("SELECT 1 FROM memory_fragments WHERE filename_key=?", (name,)).fetchone():
        return None  # A paused, expired or re-tiered row is not a completed removal.
    archived = db.execute("""SELECT work_key, json_extract(payload_json,'$.fragment.id') AS id,
        json_extract(payload_json,'$.fragment.revision') AS revision,
        json_extract(payload_json,'$.fragment.filename') AS filename,
        json_extract(payload_json,'$.fragment.tier') AS tier
        FROM memory_work_items WHERE work_type='archive' AND work_key LIKE 'defrag:%'
        AND json_extract(payload_json,'$.action')='withdraw'
        AND json_extract(payload_json,'$.fragment.filename_key')=?
        ORDER BY item_id DESC LIMIT 1""", (name,)).fetchone()
    if not archived or archived["tier"] != tier:
        return None
    expected = expected_snapshot(fragment_ref(archived), snapshots, change.get("id"), change.get("revision"))
    if expected and not matches_snapshot(archived, *expected):
        raise ValueError("归档不是读取时的版本，请重新查询")
    return {"op": "archive", "status": "unchanged", "memory_ref": fragment_ref(archived),
            "archive_ids": [archived["work_key"]], "result_ids": []}


def _withdraw(db, row, now):
    """Remove from active use, not an owner's instruction to erase all future evidence."""
    if row["protected"] or row["domain"] == "state":
        raise ValueError("人工固定分类、人工关联或近期状态受保护")
    if db.execute("SELECT 1 FROM memory_links WHERE (origin=? OR target=?) AND kind NOT IN ('related','supplements')",
                  (row["id"], row["id"])).fetchone():
        raise ValueError("不能移除带有历史替代或未知关联的碎片")
    archive_before(db, row, now, action="withdraw", keep_ref="")
    record_withdrawal(db, row, now)
    mark_important_source(db, row["id"], "withdrawn")
    db.execute("""UPDATE memory_fragments SET revision=revision+1 WHERE id IN (
        SELECT origin FROM memory_links WHERE target=? UNION SELECT target FROM memory_links WHERE origin=?
    )""", (row["id"], row["id"]))
    db.execute("DELETE FROM memory_fragments WHERE id=?", (row["id"],))


def _repair(db, row, new_filename, now):
    """Correct the label, never turn a maintenance request into new evidence."""
    name = exact_memory_filename(new_filename)
    if row["protected"] or row["domain"] == "state":
        raise ValueError("人工固定条目、关联或近期状态不能自动更名")
    if contains_sensitive_credential(name) or retired(db, name, row["content"]):
        raise ValueError("新标题含敏感信息或已被暂停、遗忘")
    if name == row["filename"]:
        return []
    if db.execute("SELECT 1 FROM memory_fragments WHERE filename_key=? AND id!=?",
                  (name.casefold(), row["id"])).fetchone():
        raise ValueError("目标名称已存在，不能覆盖；请核对是否需要合并")
    ident = row["id"]
    archive_before(db, row, now, action="repair", keep_ref=f"{row['tier']}:{name}", targets=[ident])
    record_withdrawal(db, row, now)
    mark_important_source(db, ident, "corrected")
    transfer_sources(db, ident, row["content_hash"], [(ident, name, row["content_hash"])])
    db.execute("UPDATE memory_fragments SET filename=?,filename_key=?,revision=revision+1 WHERE id=?",
               (name, name.casefold(), ident))
    return [ident]


def _change(db, change, rows, now, used, rewritten, metadata):
    op = change["op"]
    ids = [row["id"] for row in rows]
    fields = {k: change[k] for k in ("cuts", "tags", "importance", "kind") if k in change}
    if op == "repair":
        if ids[0] in used:
            raise ValueError("修复与本批操作冲突")
        return _repair(db, rows[0], change.get("new_filename"), now)
    if op == "archive":
        if fields or ids[0] in used:
            raise ValueError("归档参数不符或与本批操作冲突")
        _withdraw(db, rows[0], now)
        return []
    item = {"action": op, "id": ids[0], **fields}
    if len(ids) > 1:
        item["target"] = ids[1:] if op == "merge" else ids[1]
    current = {row["id"]: row for row in rows}
    validate_proposal(item, None, current, used, rewritten, metadata)
    return apply_proposal(db, item, op, rows, now)


def _execute(db, store, changes, snapshots):
    now = clock.current_time()
    resolved, requested = {}, set()
    for i, change in enumerate(changes):
        try:
            resolved[i] = _refs(change)
            requested.update(resolved[i])
        except (rules.MemoryError, ValueError) as exc:
            resolved[i] = str(exc)
    ids = [r[0] for tier, name in requested for r in db.execute(
        "SELECT id FROM memory_fragments WHERE tier=? AND filename_key=?", (tier, name))]
    sources = maintenance_sources(db, store, now, ids, online=True)
    available = {(r["tier"], r["filename_key"]): r for r in sources.values()}
    used, rewritten, metadata, updated = set(), set(), set(), set()
    classified = set()
    results = []
    last = db.execute("SELECT coalesce(max(item_id),0) FROM memory_work_items").fetchone()[0]
    for index, change in enumerate(changes):
        db.execute("SAVEPOINT online_change")
        try:
            refs = resolved[index]
            if isinstance(refs, str):
                raise ValueError(refs)
            if change["op"] == "archive" and refs[0] not in available and (
                    change.keys() <= {"op", "memory_ref", "id", "revision"}):
                previous = _previous_archive(db, refs[0], change, snapshots)
                if previous:
                    results.append({"index": index, **previous})
                    continue
            rows = []
            for pos, ref in enumerate(refs):
                row = available.get(ref)
                if row is None:
                    raise ValueError("记忆不存在、已失效、受保护或有在途证据；请重新查询")
                expected = expected_snapshot(fragment_ref(row), snapshots,
                                             change.get("id") if not pos else None,
                                             change.get("revision") if not pos else None)
                if change["op"] == "repair" and expected is None:
                    raise ValueError("修复标题需要读取版本；请用 list、query 或搜索取得 id 和 revision")
                if expected and not matches_snapshot(row, *expected):
                    raise ValueError("记忆已变化，请重新查询后再整理")
                rows.append(row)
            proposed = metadata.copy()
            after = _change(db, change, rows, now, used, rewritten, proposed)
        except (rules.MemoryIntegrityError, rules.MemoryConfigError, json.JSONDecodeError, UnicodeError):
            # Corrupt stored metadata is not a rejected user proposal.
            raise
        except (rules.MemoryError, ValueError) as exc:
            db.execute("ROLLBACK TO online_change")
            results.append({"index": index, "status": "rejected", "reason": str(exc)})
        else:
            op = change["op"]
            changed = bool(after) or op == "archive"
            if changed:
                metadata = proposed
                used.update(r["id"] for r in rows)
                updated.update(after)
                if op in ("archive", "repair", "merge", "split", "compact"):
                    rewritten.update(r["id"] for r in rows)
                elif op == "classify":
                    classified.update(after)
            archives = db.execute("""SELECT item_id,work_key FROM memory_work_items
                WHERE item_id>? AND work_type='archive' ORDER BY item_id""", (last,)).fetchall()
            if archives:
                last = archives[-1][0]
            results.append({"index": index, "op": op, "status": "applied" if changed else "unchanged",
                            "memory_ref": fragment_ref(rows[0]), "archive_ids": [r[1] for r in archives],
                            "result_ids": [f"f{n}" for n in after]})
        finally:
            db.execute("RELEASE online_change")
    if classified or rewritten:
        classification.discard(db, classified | rewritten)
    if used:
        db.execute("DELETE FROM memory_meta WHERE key IN ('portrait_progress','portrait_watermark')")
    entries = [{"memory_ref": fragment_ref(row), "id": f"f{row['id']}", "revision": row["revision"]}
               for ident in sorted(updated) for row in db.execute(
                   "SELECT * FROM memory_fragments WHERE id=?", (ident,))]
    return results, entries


def maintain_online(store, changes, *, snapshots=None):
    if not isinstance(changes, list) or not 1 <= len(changes) <= 20:
        raise MemoryInputError("changes 需要 1～20 个明确操作")
    # Several synchronous deletes in the same tool turn may arrive concurrently.
    deadline = time.monotonic() + 3
    while True:
        try:
            lease = memory_writer_lease(store.root, store.user)
            break
        except DefragBusyError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    try:
        with connection(store.root, store.user, write=True) as db:
            results, entries = _execute(db, store, changes, snapshots or {})
        exports = publish_archives(store, [key for r in results for key in r.get("archive_ids", [])])
    finally:
        lease.release()
    rejected = sum(r["status"] == "rejected" for r in results)
    pending = sum(value == "pending" for value in exports.values())
    error = {"category": "precondition_failed", "message": results[0]["reason"]} if rejected == len(results) else None
    return {"ok": rejected < len(results), "action": "maintain", "forgotten": False,
            **({"error": error} if error else {}),
            "status": "rejected" if rejected == len(results) else "partial" if rejected or pending else "completed",
            "applied": sum(r["status"] == "applied" for r in results), "rejected": rejected,
            "results": results, "entries": entries, "exports": exports, "archive_pending": pending}
