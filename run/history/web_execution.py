"""Durable Web dependencies, independent of page presence and the SSE journal."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import json
import time

from run.cards import CardStore, IntegrationStore, card_read_connection, session_key


_NO_PROGRESS_SECONDS = 6 * 3600


def integration_scope(db, key, generation):
    # updated_at follows record_json in the row. Even reading that timestamp can
    # traverse overflow pages for an entire long run; retirement only needs IDs.
    return db.execute(
        "SELECT rowid,integration_id,response_closed,owner_pid,owner_token,"
        "json_extract(record_json,'$.owner_identity') AS owner_identity "
        "FROM card_integrations "
        "WHERE session_key=? AND generation=? ORDER BY rowid DESC",
        (key, generation),
    ).fetchall()


def integration_marker(db, key, generation):
    row = db.execute(
        "SELECT rowid,integration_id FROM card_integrations WHERE session_key=? AND generation=? "
        "ORDER BY rowid DESC LIMIT 1", (key, generation),
    ).fetchone()
    return tuple(row) if row else None


def _owner_lost(row):
    from run.cards import IntegrationStore

    try:
        identity = json.loads(row["owner_identity"]) if row["owner_identity"] else {}
    except (TypeError, ValueError):
        identity = {}
    return IntegrationStore._owner_lost({
        "owner_pid": row["owner_pid"],
        "owner_token": row["owner_token"],
        "record_json": json.dumps({"owner_identity": identity}),
    })


def _dependency_binding(record, generation, ids, roots):
    own_generation = record.get("cardstream_generation")
    if own_generation and own_generation != generation:
        return ""
    iid = record.get("cardstream_integration_id")
    if not iid:
        parent = roots.get(record.get("root_task_id"), {})
        if not record.get("attempt_id") or record["attempt_id"] == parent.get("attempt_id"):
            iid = parent.get("cardstream_integration_id")
    if iid in ids:
        return "bound" if own_generation and record.get("cardstream_integration_id") else "unknown"
    return "unknown" if iid and own_generation == generation else ""


def _shell_exit_unverified(record):
    from run.tools import required_shell_state

    if record.get("execution_exit_unverified") is True:
        return True
    error = record.get("error")
    code = str((error or {}).get("code") or record.get("stop_reason") or "")
    if code in {"background_identity_unknown", "background_timeout_identity_unknown"}:
        return True
    return (
        record.get("status") not in {"starting", "running", "cancelling"}
        and required_shell_state(record) == "owner_unknown"
    )


def _shell_view(entry):
    from run.tools import JOB_ACTIVE_STATUSES, JOB_TERMINAL_STATUSES, required_shell_state

    record = entry["record"]
    binding = entry["binding"]
    status = str(record.get("status") or "")
    requested = bool(record.get("cancel_requested") or record.get("run_stop_requested"))
    unverified = _shell_exit_unverified(record)
    receipt_pending = required_shell_state(record) == "result_pending"
    confirmed = bool(
        binding == "bound"
        and status in JOB_TERMINAL_STATUSES
        and requested
        and not unverified
        and not receipt_pending
    )
    error = record.get("error")
    code = str((error or {}).get("code") or record.get("stop_reason") or "")
    if binding != "bound":
        reason = "owner_unknown"
    elif unverified:
        reason = "identity_unknown" if code in {
            "background_identity_unknown", "background_timeout_identity_unknown",
        } else "execution_exit_unverified"
    elif status in JOB_ACTIVE_STATUSES:
        reason = "stopping" if requested else "required_shell"
    elif status in JOB_TERMINAL_STATUSES:
        if receipt_pending:
            reason = "result_pending"
        elif confirmed:
            reason = "stopped"
        else:
            reason = "terminal"
    else:
        reason = "owner_unknown"
    return {
        "job_id": str(record.get("job_id") or ""),
        "status": status,
        "stoppable": bool(binding == "bound" and status in JOB_ACTIVE_STATUSES),
        "requested": requested,
        "confirmed": confirmed,
        "reason": reason,
    }


def shell_dependency_view(entry):
    return _shell_view(entry)


def web_shell_dependencies(root, user, sid):
    """Read only the session's durable Shell dependencies without mutating them."""
    from run.agents import TaskLedger
    from run.tools import ShellInbox, required_shell_state

    key = session_key("web", sid)
    with card_read_connection(root, user) as db:
        if db is None:
            return []
        row = db.execute(
            "SELECT generation FROM card_sessions WHERE session_key=? AND lifecycle!='deleted'",
            (key,),
        ).fetchone()
        if row is None:
            return []
        integrations = integration_scope(db, key, row["generation"])
    if not integrations:
        return []
    ids = {integration["integration_id"] for integration in integrations}
    ledger = TaskLedger(root, user)
    tasks = ledger.execution_records("web", sid, include_events=False)
    roots = {task["id"]: task for task in tasks if not task.get("root_task_id")}
    entries = []
    for job in ShellInbox(root, user, "web", sid).records():
        binding = _dependency_binding(job, row["generation"], ids, roots)
        reason = required_shell_state(job, expects_receipt=bool(binding))
        if reason and binding:
            entries.append({"record": job, "binding": binding, "reason": reason})
    return sorted(
        entries,
        key=lambda entry: (
            str(entry["record"].get("started_at") or ""),
            str(entry["record"].get("job_id") or ""),
        ),
    )


def web_dependencies(root, user, sid, generation, integrations):
    """Read task and Shell facts without settling, publishing or signalling jobs."""
    from run.agents import FINAL_TASK_STATUSES, TaskLedger
    from run.tools import ShellInbox, required_shell_state

    ids = {row["integration_id"] for row in integrations}
    ledger = TaskLedger(root, user)
    if not ids:
        return ledger, []
    tasks = ledger.execution_records("web", sid, include_events=False)
    roots = {task["id"]: task for task in tasks if not task.get("root_task_id")}
    blocks = []

    for task in tasks:
        if not task.get("root_task_id") or not task.get("required", True):
            continue
        owner = _dependency_binding(task, generation, ids, roots)
        live = task.get("execution_live") or task["status"] not in FINAL_TASK_STATUSES
        if owner and (live or not task.get("card_result_seq")):
            reason = ("owner_unknown" if owner == "unknown" or task.get("reconcile_unverified") else
                      "child_live" if live else "result_pending")
            blocks.append((reason, "child", task))
    for job in ShellInbox(root, user, "web", sid).records():
        owner = _dependency_binding(job, generation, ids, roots)
        reason = required_shell_state(job, expects_receipt=bool(owner))
        if reason and owner:
            blocks.append((reason if owner == "bound" else "owner_unknown", "shell", job))
    return ledger, blocks


def repair_web_receipts(ledger, sid, blocks):
    """Idempotent publication of terminal facts only; never reconcile an active Shell job."""
    from run.tools import publish_background_result

    for reason, kind, record in blocks:
        if kind == "shell" and reason == "result_pending":
            publish_background_result(ledger.root, ledger.user, record)
        elif kind == "child" and reason == "result_pending":
            ledger._append_card_result(record["id"], "web", sid)


def dependency_recovery_sessions(root, user):
    from run.agents import TaskLedger
    from run.tools import web_shell_sessions

    return TaskLedger(root, user).web_dependency_sessions() | web_shell_sessions(root, user)


def _execution_snapshot(root, user, sid, now):
    key = session_key("web", sid)
    with card_read_connection(root, user) as db:
        if db is None:
            return None
        row = db.execute("SELECT generation,lifecycle,last_seq FROM card_sessions "
                         "WHERE session_key=? AND lifecycle!='deleted'", (key,)).fetchone()
        if row is None:
            return None
        integrations = integration_scope(db, key, row["generation"])
        if not integrations:
            return None
        reasons = Counter({"integration_open": sum(not i["response_closed"] for i in integrations)})
        reasons["owner_lost"] = sum(
            1 for integration in integrations
            if not integration["response_closed"] and _owner_lost(integration)
        )
        reasons["tool_live"] = db.execute(
            "SELECT count(*) FROM card_tool_executions t JOIN card_integrations i USING(integration_id) "
            "WHERE i.session_key=? AND i.generation=? AND t.execution_live=1 AND NOT "
            "(t.status='interrupted_unknown' AND "
            "coalesce(json_extract(i.record_json,'$.recovery.tools_detached'),0)=1)",
            (key, row["generation"]),
        ).fetchone()[0]
        card = db.execute("SELECT created_at FROM context_cards WHERE session_key=? AND seq=?",
                          (key, row["last_seq"])).fetchone()
        latest = db.execute(
            "SELECT i.integration_id,i.updated_at,"
            "json_extract(coalesce(m.value_json,i.record_json),'$.recovery.reason') AS recovery_reason,"
            "json_extract(coalesce(m.value_json,i.record_json),'$.recovery.unknown_executions') AS unknown_executions "
            "FROM card_integrations i LEFT JOIN card_integration_metadata m USING(integration_id) "
            "WHERE i.integration_id=?", (integrations[0]["integration_id"],),
        ).fetchone()
    _, blocks = web_dependencies(root, user, sid, row["generation"], integrations)
    shells = web_shell_dependencies(root, user, sid)
    if not blocks and not any(reasons.values()):
        return row, integrations, reasons, blocks, latest, False, shells
    progress = [latest["updated_at"], card["created_at"] if card else ""]
    for _, _, record in blocks:
        progress.extend(record.get(k) for k in ("created_at", "started_at", "finished_at", "_last_event_at"))
        progress.extend(event.get("at") for event in record.get("events", ()))
    # Only a potentially stalled execution needs old timestamps. A newer
    # receipt from an earlier integration also counts as visible progress.
    if _no_progress(now, progress) and len(integrations) > 1:
        with card_read_connection(root, user) as db:
            if db is None:
                return None
            progress.extend(r[0] for r in db.execute(
                "SELECT updated_at FROM card_integrations WHERE session_key=? AND generation=?",
                (key, row["generation"])))
    return row, integrations, reasons, blocks, latest, _no_progress(now, progress), shells


def _no_progress(now, progress):
    stamps = (
        datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        for value in progress if value
    )
    return now - max(stamps) >= _NO_PROGRESS_SECONDS


def reconcile_web_execution(root, user, sid, *, now):
    """Progress existing execution records without a page lease or an archive attempt."""
    from run.agents import FINAL_TASK_STATUSES, TaskLedger
    from run.infra import record_runtime_event
    from run.tools import required_shell_state, settle_required_shell_exit

    store = CardStore(root, user)
    integration = IntegrationStore(store, "web", sid, "")
    recovered = len(integration.recover_interrupted())
    snapshot = _execution_snapshot(root, user, sid, now)
    if not snapshot or snapshot[0]["lifecycle"] != "open":
        return recovered
    row, integrations, reasons, blocks, latest, no_progress, _shells = snapshot
    ledger = TaskLedger(root, user)
    receipts = []
    for reason, kind, record in blocks:
        if kind == "child":
            if reason != "result_pending":
                record = ledger.reconcile_execution(record)
                if record is None or record.get("execution_live"):
                    continue
                if (record["status"] in FINAL_TASK_STATUSES and not record.get("card_result_seq")
                        and record.get("cardstream_generation") == row["generation"]
                        and record.get("cardstream_integration_id") in {i["integration_id"] for i in integrations}):
                    reason = "result_pending"
        elif reason in {"required_shell", "owner_unknown"} and (
            record.get("cardstream_generation") == row["generation"]
            and record.get("cardstream_integration_id") in {i["integration_id"] for i in integrations}
        ):
            record = settle_required_shell_exit(root, user, record, now=now)
            reason = required_shell_state(record)
        if reason == "result_pending":
            receipts.append((reason, kind, record))
    repair_web_receipts(ledger, sid, receipts)
    if no_progress and (any(reasons.values()) or blocks):
        with store.db(write=True) as db:
            reported = db.execute(
                "UPDATE card_integrations SET record_json=json_set(record_json,'$.no_progress_reported_at',?) "
                "WHERE integration_id=? AND updated_at=? AND generation=? "
                "AND json_extract(record_json,'$.no_progress_reported_at') IS NULL "
                "AND EXISTS(SELECT 1 FROM card_sessions s WHERE s.session_key=card_integrations.session_key "
                "AND s.lifecycle='open' AND s.generation=card_integrations.generation AND s.last_seq=?)",
                (datetime.fromtimestamp(now, timezone.utc).isoformat(), latest["integration_id"],
                 latest["updated_at"], row["generation"], row["last_seq"]),
            ).rowcount
        if reported:
            record_runtime_event(root, user, category="backend", name="web_session_no_visible_progress",
                                 status="running", session_id=sid, error_type="NoVisibleProgress")
    return recovered


def web_execution_state(root, user, sid):
    """Read-only execution state when no response stream is open."""
    snapshot = _execution_snapshot(root, user, sid, time.time())
    if snapshot is None:
        return None
    _, _, reasons, blocks, latest, no_progress, shells = snapshot
    shell_views = [shell_dependency_view(entry) for entry in shells]
    reasons.update(reason for reason, _, _ in blocks)
    if any(reasons.values()):
        if reasons["owner_unknown"]:
            status = "owner_unknown"
        elif reasons["result_pending"]:
            status = "result_pending"
        elif reasons["owner_lost"] and any(
            reasons[key] for key in ("tool_live", "child_live", "required_shell")
        ):
            status = "owner_unknown"
        elif reasons["owner_lost"]:
            status = "interrupted"
        else:
            status = "active"
        return {"status": status, "blockers": dict(+reasons),
                "no_visible_progress": no_progress, "shells": shell_views}
    if latest["recovery_reason"] == "owner_lost":
        return {
            "status": "interrupted",
            "unknown_tool_count": latest["unknown_executions"] or 0,
            "shells": shell_views,
        }
    return None
