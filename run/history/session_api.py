"""User-facing CardStream session operations; never fabricate an old window."""
from __future__ import annotations

import json
from uuid import uuid4

from run.cards import CardConflictError, CardStore, card_read_connection, json_text, session_key
from run.config import load_config
from run.history.index_core import find_record, new_conversation_id, reserve_session, _now
from run.history.registry_store import mutate_registry_record
from run.history.session_listing import query_session_page, query_session_records
from run.history.session_ops import close_session, update_title
from run.history.session_payload import session_payload
from run.history.session_tags import unlink_session_tags

HistoryError = CardConflictError

_UNPURGED = (
    "(lifecycle!='deleted' OR last_seq>0 OR record_json!='{}' OR EXISTS("
    "SELECT 1 FROM card_integrations i WHERE i.session_key=card_sessions.session_key))"
)


def ensure_session_appendable(root, user, source, session_id):
    record = CardStore(root, user).session(source, session_id) if CardStore(root, user).path.is_file() else None
    if record and record["lifecycle"] != "open":
        raise HistoryError("对话已经结束或删除，请创建新对话")


def queue_memory_extraction(root, user, source, session_id, *, target_seq=None, reason="session_closed"):
    record = find_record(root, user, source, session_id)
    if record is None:
        return {"status": "skipped", "reason": "no_history"}
    target = min(record["last_seq"], target_seq if target_seq is not None else record["last_seq"])
    if target <= record["memory_processed_seq"]:
        return {"status": "skipped", "reason": "already_processed", "target_seq": target}
    from run.memory import memory_extraction_mode
    if memory_extraction_mode(load_config(user, root)) == "disabled":
        return {"status": "skipped", "reason": "memory_extraction_disabled"}
    def queue(current):
        current.update(memory_target_seq=max(target, int(current.get("memory_target_seq") or 0)),
                       memory_queue_reason=reason, memory_queued_at=_now(), memory_retry_at="")
        if not current.get("memory_claim_id"):
            current["memory_status"] = "queued"
        return current
    updated = mutate_registry_record(root, user, source, session_id, queue)
    if updated is None:
        return {"status": "skipped", "reason": "no_history"}
    return {"status": updated["memory_status"], "target_seq": updated["memory_target_seq"],
            "processed_seq": updated["memory_processed_seq"]}


def list_sessions(root, user, source=None, **filters):
    return [session_payload(record) for record in query_session_records(
        root, user, source=source, **filters)[0]]


def list_sessions_page(root, user, source=None, **filters):
    records, more, tag_name = query_session_page(root, user, source=source, **filters)
    return [session_payload(record) for record in records], more, tag_name


def rename_session(root, user, source, session_id, title):
    return int(update_title(root, user, source, session_id, title) is not None)


def _hide(db, key):
    CardStore.require_idle(db, key)
    unlink_session_tags(db, key)
    db.execute("UPDATE card_sessions SET lifecycle='deleted',updated_at=? WHERE session_key=?",
               (_now(), key))
    db.execute("DELETE FROM card_bindings WHERE session_key=?", (key,))
    db.execute("DELETE FROM card_leases WHERE session_key=?", (key,))


def _purge(db, keys):
    """Erase history in the caller's write transaction, retaining empty tombstones."""
    if not keys:
        return []
    # Scope overwrites to the actual purge, not ordinary writes or "new chat".
    previous = db.execute("PRAGMA secure_delete").fetchone()[0]
    db.execute("PRAGMA secure_delete=ON")
    try:
        return _erase_sessions(db, keys)
    finally:
        db.execute(f"PRAGMA secure_delete={previous}")


def _erase_sessions(db, keys):
    identities = []
    for key in keys:
        CardStore.require_idle(db, key)
    guard = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='cards_raw_no_delete'"
    ).fetchone()[0]
    # BEGIN IMMEDIATE excludes other writers. Rollback restores both the data
    # and this guard if any statement fails; context maintenance stays protected.
    db.execute("DROP TRIGGER cards_raw_no_delete")
    for key in keys:
        identities.append(tuple(db.execute(
            "SELECT source,session_id,generation FROM card_sessions WHERE session_key=?", (key,),
        ).fetchone()))
        unlink_session_tags(db, key)
        db.execute(
            "INSERT INTO card_text_fts(card_text_fts,rowid,text) "
            "SELECT 'delete',rowid,coalesce(json_extract(raw_payload,'$.text'),'') "
            "FROM context_cards WHERE session_key=? AND raw_kind IN ('user_text','agent_text')",
            (key,),
        )
        db.execute("DELETE FROM context_cards WHERE session_key=?", (key,))
        db.execute(
            "DELETE FROM card_tool_executions WHERE integration_id IN "
            "(SELECT integration_id FROM card_integrations WHERE session_key=?)", (key,),
        )
        db.execute("DELETE FROM card_integrations WHERE session_key=?", (key,))
        db.execute("DELETE FROM card_bindings WHERE session_key=?", (key,))
        db.execute("DELETE FROM card_leases WHERE session_key=?", (key,))
        db.execute(
            "UPDATE card_sessions SET lifecycle='deleted',generation=?,last_seq=0,"
            "view_epoch=view_epoch+1,active_tokens=0,meter_key='',memory_processed_seq=0,"
            "record_json='{}',updated_at=? WHERE session_key=?", (uuid4().hex, _now(), key),
        )
    db.execute(guard)
    return identities


def delete_session(root, user, source, session_id):
    from run.memory import revoke_purged_memory_sources
    store = CardStore(root, user)
    if not store.path.is_file():
        return 0
    key = session_key(source, session_id)
    with store.db(write=True) as db:
        if not db.execute("SELECT 1 FROM card_sessions WHERE session_key=? AND " + _UNPURGED,
                          (key,)).fetchone():
            return 0
        identities = _purge(db, [key])
    revoke_purged_memory_sources(root, user, identities)
    return 1


def delete_all_sessions(root, user, source=None, *, client_id=""):
    import time
    from run.memory import revoke_purged_memory_sources
    store = CardStore(root, user)
    if not store.path.is_file():
        return 0, 0
    with store.db(write=True) as db:
        sql, args = "SELECT session_key FROM card_sessions WHERE " + _UNPURGED, []
        if source is not None:
            sql += " AND source=?"
            args.append(source)
        keys = [row[0] for row in db.execute(sql, args)]
        for key in keys:
            others = db.execute("SELECT 1 FROM card_leases WHERE session_key=? AND released=0 "
                                "AND expires_at>? AND client_id!=?", (key, time.time(), client_id)).fetchone()
            if others:
                raise HistoryError("仍有其他页面占用会话，未删除任何会话")
        identities = _purge(db, keys)
    revoke_purged_memory_sources(root, user, identities)
    # The second count is for legacy files; user files are not removed.
    return len(keys), 0


def clear_session(root, user, source, session_id):
    """End this identity and create a fresh one; RAW is never erased/reused."""
    close_session(root, user, source, session_id)
    identity = new_conversation_id()
    active_key = f"{source}:{user}" if source == "cli" else None
    reserve_session(root, user, source, identity, active_key=active_key)
    return identity


def session_messages(root, user, source, session_id, *, limit=500):
    store = CardStore(root, user)
    if not store.path.is_file():
        return []
    return [{"role": "user" if card.raw_kind == "user_text" else "assistant",
             "content": card.raw_payload.get("text", ""), "seq": card.seq,
             "integration_id": card.integration_id, "level": card.raw_level}
            for card in store.raw_page(source, session_id, limit=limit)
            if card.raw_kind in {"user_text", "agent_text"}]


def session_statistics(root, user, source, session_id, *, usage_only=False):
    from run.cards import usage as accounting
    from run.infra import merge_usage_dict
    key = session_key(source, session_id)
    result = {"integration_count": 0, "tool_calls": 0, "usage": accounting.session_usage(None)}
    with card_read_connection(root, user) as db:
        if db is None:
            return result
        row = None
        if db.execute("PRAGMA user_version").fetchone()[0] >= 11:
            row = db.execute("SELECT * FROM usage_totals WHERE axis='session' AND bucket=?", (key,)).fetchone()
        if row is not None:
            result["usage"] = accounting.session_usage(row)
            result["tool_calls"] = row["tool_count"]
        else:
            # Read-only v9/v10 or an importer without any request receipts.
            for entry in db.execute(
                "SELECT json_extract(m.value_json,'$.usage') FROM card_integrations i "
                "JOIN card_integration_metadata m USING(integration_id) WHERE session_key=?", (key,)
            ):
                merge_usage_dict(result["usage"], json.loads(entry[0]) if entry[0] else {})
            if not usage_only:
                result["tool_calls"] = db.execute(
                    "SELECT count(*) FROM card_tool_executions t JOIN card_integrations USING(integration_id) "
                    f"WHERE session_key=? AND {accounting.TOOL_STARTED}",
                    (key, *accounting.SYNTHETIC_STATUSES)).fetchone()[0]
        if not usage_only:
            result["integration_count"] = db.execute(
                "SELECT count(*) FROM card_integrations WHERE session_key=?", (key,)).fetchone()[0]
    return result


def integration_usage_rows(root, user, *, start="", end=""):
    """Aggregates retain their integration timestamp; callers mark daily estimates."""
    store = CardStore(root, user)
    if not store.path.is_file():
        return
    with card_read_connection(root, user) as db:
        if db is None:
            return
        sql = ("SELECT i.updated_at,json_extract(m.value_json,'$.usage') AS usage FROM card_integrations i "
               "JOIN card_integration_metadata m USING(integration_id) "
               "JOIN card_sessions s USING(session_key) WHERE s.lifecycle!='deleted'")
        args = []
        if start:
            sql += " AND i.updated_at>=?"
            args.append(start)
        if end:
            sql += " AND i.updated_at<?"
            args.append(end)
        rows = db.execute(sql, args).fetchall()
    for row in rows:
        yield {"occurred_at": row["updated_at"], "usage": json.loads(row["usage"]) if row["usage"] else {}}


def withdraw_last_integration(root, user, source, session_id, *, expected_integration_id,
                              expected_integration_count, expected_prompt):
    """UI resend withdraws VIEW only; the original integration stays in RAW."""
    store = CardStore(root, user)
    key = session_key(source, session_id)
    with store.db(write=True) as db:
        CardStore.require_idle(db, key)
        state = db.execute("SELECT * FROM card_sessions WHERE session_key=? AND lifecycle='open'",
                           (key,)).fetchone()
        count = db.execute("SELECT count(*) FROM card_integrations WHERE session_key=?", (key,)).fetchone()[0]
        if state is None or not count or expected_integration_count != count:
            raise HistoryError("整合列表已改变，请刷新后重试")
        last = db.execute(
            "SELECT i.integration_id,i.record_json FROM card_integrations i "
            "LEFT JOIN card_integration_metadata m USING(integration_id) WHERE i.session_key=? "
            "AND NOT coalesce(json_extract(coalesce(m.value_json,i.record_json),'$.withdrawn'),0) "
            "ORDER BY i.created_at DESC,i.integration_id DESC LIMIT 1", (key,),
        ).fetchone()
        if last is None:
            raise HistoryError("该整合已经撤回，不能重复撤回")
        # VIEW withdrawal keeps the RAW count; even two identical inputs must never share a target.
        if last["integration_id"] != expected_integration_id:
            raise HistoryError("目标整合已撤回或不再是最新一轮，请刷新后重试")
        first = db.execute("SELECT raw_payload FROM context_cards WHERE integration_id=? "
                           "AND raw_kind='user_text' AND raw_level='initial' ORDER BY seq LIMIT 1",
                           (last["integration_id"],)).fetchone()
        original = json.loads(first[0]) if first is not None else {}
        if original.get("text") != expected_prompt or (not expected_prompt.strip() and not original.get("attachments")):
            raise HistoryError("原始输入不匹配，不修改前台")
        # A separate suffix can be withdrawn without changing the earlier summary.
        if db.execute(
            "SELECT 1 FROM context_cards WHERE session_key=? AND integration_id=? "
            "AND (view_kind='summary' OR absorbed_by IS NOT NULL OR seq <= ("
            "SELECT seq FROM context_cards "
            "WHERE session_key=? AND token_active=1 AND view_kind='summary')) LIMIT 1",
            (key, last["integration_id"], key),
        ).fetchone():
            raise HistoryError("该轮内容已合并进压缩摘要，无法单独撤回；可发送新消息修正")
        tokens = db.execute("SELECT coalesce(sum(view_tokens),0) FROM context_cards "
                            "WHERE integration_id=? AND token_active=1", (last["integration_id"],)).fetchone()[0]
        db.execute("UPDATE context_cards SET token_active=0,view_revision=view_revision+1 "
                   "WHERE integration_id=? AND token_active=1", (last["integration_id"],))
        db.execute("UPDATE card_sessions SET active_tokens=active_tokens-?,view_epoch=view_epoch+1,updated_at=? "
                   "WHERE session_key=?", (tokens, _now(), key))
        record = {**json.loads(last["record_json"]), "withdrawn": True}
        db.execute("UPDATE card_integrations SET record_json=? WHERE integration_id=?",
                   (json_text(record), last["integration_id"]))
        return {"withdrawn": True, "integration_id": last["integration_id"],
                "raw_preserved": True, "integration_count": count,
                "prompt": expected_prompt, "content": original.get("content") or []}
