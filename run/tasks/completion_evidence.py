"""Read-only verification of manual backfill against this Run's real tool cards."""
from __future__ import annotations

import json

from run.tasks.errors import PlanError
from run.tasks.execution_support import _next_step


class EvidenceRequired(PlanError):
    code = "step_completion_evidence_required"

    def __init__(self):
        super().__init__("暂停计划只能补记当前可执行步骤，需本轮唯一、未使用且参数完全匹配的成功工具回执")


def current_step(plan):
    running = [s for s in plan["steps"] if s["status"] == "running"]
    if not running:
        return _next_step(plan)
    finished = {s["step_id"] for s in plan["steps"] if s["status"] in {"completed", "skipped"}}
    if len(running) == 1 and finished.issuperset(running[0]["depends_on"]):
        return running[0]
    return None


def _success(payload):
    result = payload.get("result")
    if not isinstance(result, dict) or result.get("ok") is not True:
        return False
    for value in (result, result.get("result"), result.get("execution"), payload.get("execution")):
        if not isinstance(value, dict):
            continue
        if (value.get("ok") is False or value.get("executed") is False
                or any(value.get(key) for key in ("duplicate", "cached", "still_running", "execution_live"))
                or value.get("status") in {"failed", "duplicate_blocked", "not_executed", "running", "queued",
                                           "pending", "cancelled", "timed_out"}):
            return False
    return True


def completion_receipt(store, plan, step, context):
    from run.cards import CardStore

    name, args = step.get("tool_name"), step.get("tool_arguments")
    run_id, integration = context.get("run_id"), context.get("integration_id")
    if (not run_id or not integration or not name or name == "task_plan"
            or name.startswith("plan_") or not args
            or current_step(plan) != step or context.get("task_plan_mode")):
        raise EvidenceRequired()
    matches = []
    with CardStore(store.root, store.user).inspect() as db:
        if db is None:
            raise EvidenceRequired()
        # An open integration can still rely on its host binding. After closure
        # require a durable Run identity, including the model request snapshot.
        rows = db.execute(
            """SELECT t.execution_id,t.original_call,c.raw_payload
               FROM card_tool_executions t
               JOIN card_integrations i ON i.integration_id=t.integration_id
               JOIN card_sessions s ON s.session_key=i.session_key AND s.generation=i.generation
               JOIN context_cards c ON c.session_key=s.session_key AND c.integration_id=i.integration_id
                  AND c.seq=t.last_result_seq AND c.event_key=t.execution_id||':result'
               WHERE i.integration_id=? AND s.lifecycle='open' AND c.raw_kind='tool_result'
                 AND s.source=? AND s.session_id=? AND t.execution_live=0
                 AND t.status='completed' AND t.started_at!=''
                 AND json_extract(t.original_call,'$.name')=?
                 AND coalesce(json_extract(i.record_json,'$.run_id'),
                              json_extract(i.record_json,'$.todo_board.run_id'),
                              json_extract(i.record_json,'$.decision_checkpoint.run_id'),
                              json_extract(i.record_json,'$.context_window.context_policy.run_id'),
                              CASE WHEN i.response_closed=0 THEN ? END)=?""",
            (integration, plan["source"], plan["session_id"], name, run_id, run_id),
        )
        for row in rows:
            call = json.loads(row["original_call"])
            if json.dumps(call.get("arguments"), sort_keys=True) != json.dumps(args, sort_keys=True):
                continue
            if _success(json.loads(row["raw_payload"])):
                matches.append(row["execution_id"])
                if len(matches) > 1:
                    break
    if len(matches) != 1:
        raise EvidenceRequired()
    return matches[0]
