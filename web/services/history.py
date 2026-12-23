"""Bounded RAW card history. UI groups are integrations, never context windows."""
from __future__ import annotations

import json
from pathlib import Path
from run.cards import card_read_connection, checkpoint_body, checkpoint_metadata, session_key
from run.history import session_record
from run.cards import usage as accounting
from run.infra import merge_usage_dict
from run.extensions import public_media_assets
from run.tasks import PLAN_ID_RE
from run.tools import stop_snapshot_arguments
from web.errors import InvalidRequestError, NotFoundError, WebServiceError
from web.services.history_layers import pending_tools, process_page, tool_summary, turn_page
from web.services._paths import _reject_link_path, _safe_relative_target
from web.services.native_media import MediaSources, media_inputs


def _plan_execution_id(text):
    if not isinstance(text, str):
        return None
    lines = text.split("\n", 2)
    if (len(lines) < 2 or lines[0] not in {"【任务计划连续执行】", "【任务计划自动执行】"}
            or not lines[1].startswith("计划 ID：")):
        return None
    plan_id = lines[1].removeprefix("计划 ID：").strip()
    return plan_id if PLAN_ID_RE.fullmatch(plan_id) else None


def _plan_runs(integrations, saved_records):
    """Identify related runs before deciding which turns can be folded."""
    by_integration = {}
    for iid, row in integrations.items():
        if saved_records[iid].get("withdrawn"):
            continue
        created = row["plan_creation_id"]
        executing = row["plan_execution_id"] or _plan_execution_id(row["plan_prompt"])
        if not (plan_id := created or executing):
            continue
        by_integration[iid] = {"task_plan_id": plan_id,
                               "task_plan_stage": "creation" if created else "execution"}
    return by_integration


def _page_usage(db, key, page_ids, integrations, saved_records, runs):
    """Resolve late receipts before summing all closed runs of a visible plan."""
    latest = {run["task_plan_id"]: iid for iid, run in runs.items()}
    visible = {plan for plan, iid in latest.items() if iid in page_ids and integrations[iid]["response_closed"]
               and runs[iid]["task_plan_stage"] == "execution"}
    related = {iid: run["task_plan_id"] for iid, run in runs.items() if run["task_plan_id"] in visible}
    for iid, summary in accounting.turn_totals(db, key, page_ids.union(related)).items():
        if iid in saved_records:
            saved_records[iid]["usage"] = accounting.inclusive(saved_records[iid].get("usage") or {}, summary)
    totals = {}
    keys = ("prompt_tokens", "completion_tokens", "input_tokens", "output_tokens", "total_tokens",
            "cached_prompt_tokens", "cache_miss_tokens", "provider_request_count", "estimated")
    for iid, plan_id in related.items():
        if integrations[iid]["response_closed"]:
            total = totals.setdefault(plan_id, {"usage": {}, "elapsed_ms": 0})
            saved = saved_records[iid]
            usage = saved.get("usage") or {}
            merge_usage_dict(total["usage"], {key: usage[key] for key in keys if key in usage})
            total["elapsed_ms"] += int(saved.get("elapsed_ms") or 0)
    for plan_id, total in totals.items():
        runs[latest[plan_id]]["task_plan_total"] = total


def _tool_text_preview(value):
    return (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)), False


def _attachments(service, user, values):
    result, seen = [], set()
    if not isinstance(values, list) or not values:
        return result
    root = (service.root / "users" / user / "file_upload").resolve()
    for item in values:
        if not isinstance(item, dict):
            continue
        asset = str(item.get("asset_id") or "")
        name = Path(str(item.get("name") or "attachment")).name[:255]
        path = str(item.get("relative_path") or "").replace("\\", "/").strip("/")
        scope, available = str(item.get("scope") or "external"), False
        try:
            size = max(0, int(item.get("size") or 0))
        except (TypeError, ValueError):
            size = 0
        if scope == "file_upload" and path:
            try:
                _, target = _safe_relative_target(root, path)
                _reject_link_path(root, target)
                available = target.is_file() and not target.is_symlink() and (
                    not size or target.stat().st_size == size)
            except (OSError, WebServiceError):
                available = False
        else:
            scope, path = "external", ""
        key = asset or f"{scope}\0{path}\0{name}"
        if key in seen:
            continue
        seen.add(key)
        result.append({"asset_id": asset, "name": name, "scope": scope, "relative_path": path,
                       "available": available, "media_kind": item.get("media_kind", "file"),
                       "mime_type": item.get("mime_type", "application/octet-stream"),
                       "size": size, "checksum_sha256": item.get("checksum_sha256", "")})
    return result


def _artifacts(service, user, values):
    fields = ("asset_id", "type", "name", "scope", "path", "mime_type", "size",
              "checksum_sha256", "duration_ms")
    result = []
    for value in values if isinstance(values, list) else []:
        if not isinstance(value, dict) or value.get("scope") != "download":
            continue
        safe = public_media_assets(
            [{**value, "relative_path": value.get("path", ""), "path": ""}],
            root=service.root, user=user)
        if safe and safe[0]["scope"] == "download":
            result.append({**{key: value[key] for key in fields if key in value},
                           "path": safe[0]["relative_path"]})
    return result


def _user_message(service, user, row, number, payload):
    metadata = payload.get("metadata") or {}
    result = {
        "integration_id": row["integration_id"], "seq": row["seq"], "card_id": row["card_id"],
        "level": row["raw_level"], "integration_number": number, "role": "user",
        "content": str(payload.get("text") or ""),
        "attachments": _attachments(service, user, payload.get("attachments")),
        "metadata": {key: metadata[key] for key in ("origin",)
                     if key in metadata and isinstance(metadata[key], (str, int, float, bool, type(None)))},
    }
    if row["raw_level"] == "initial" and metadata.get("capability_references"):
        from store.runtime.references import public_snapshot
        result["capability_references"] = [
            public_snapshot(snapshot) for snapshot in metadata["capability_references"]
        ]
    return result


def summary_card(root: Path, user: str, source: str, session_id: str) -> dict:
    key = session_key(source, session_id)
    stats = dict(active_tokens=0, active_cards=0, last_seq=0, view_epoch=0)
    summary = None
    with card_read_connection(root, user) as db:
        state = db.execute(
            "SELECT active_tokens,last_seq,view_epoch FROM card_sessions "
            "WHERE session_key=? AND lifecycle!='deleted'", (key,),
        ).fetchone() if db is not None else None
        if db is not None and state is not None:
            stats.update(dict(state))
            stats["active_cards"] = db.execute(
                "SELECT count(*) FROM context_cards WHERE session_key=? AND token_active=1", (key,),
            ).fetchone()[0]
            row = db.execute(
                "SELECT card_id,seq,view_revision,compression_stage,view_tokens,view_payload "
                "FROM context_cards WHERE session_key=? AND token_active=1 AND view_kind='summary'",
                (key,),
            ).fetchone()
            if row is not None:
                summary = dict(row)
                payload = json.loads(summary.pop("view_payload"))
                meta = checkpoint_metadata(payload)
                if meta is not None:
                    summary.update(
                        covered_through_seq=meta["covered_through_seq"], absorbed_count=meta["absorbed_count"],
                        retained_user_seqs=meta["retained_user_seqs"], created_at=meta.get("created_at"),
                    )
                else:
                    # The legacy host is the first absorbed card, not the end of coverage.
                    through, absorbed = db.execute(
                        "SELECT max(seq),count(*) FROM context_cards WHERE session_key=? "
                        "AND (card_id=? OR absorbed_by=?)", (key, row["card_id"], row["card_id"]),
                    ).fetchone()
                    summary.update(covered_through_seq=through, absorbed_count=absorbed,
                                   retained_user_seqs=[], created_at=None)
                summary["format"], summary["checkpoint_text"] = checkpoint_body(payload)
                if summary["format"] == "json":
                    summary["checkpoint_text"] = json.dumps(json.loads(summary["checkpoint_text"]),
                                                           ensure_ascii=False, indent=2)
    return {"session_id": session_id, "source": source, "has_summary": summary is not None,
            "summary": summary, "context_stats": stats}


def history(service, user, session_id, *, source="web", limit=None, before=None,
            view="raw", integration_id=None, after=None, tool_seq=None):
    scoped = view in {"process", "tool"}
    if (view not in {"raw", "turns", "process", "tool", "recovery"} or scoped != bool(integration_id)
            or (view == "recovery" and before is None)
            or (view == "tool") != (tool_seq is not None)
            or (after is not None and view != "process") or (before is not None and view == "tool")):
        raise InvalidRequestError("历史读取范围无效")
    anchors, bounds = {}, {}
    name = service.require_user(user)
    source = service.require_history_source(source)
    identity = service.require_session_id(session_id)
    key = session_key(source, identity)
    size = max(1, min(500, int(limit or 100)))
    with card_read_connection(service.root, name) as db:
        if db is None or (row := db.execute(
            "SELECT * FROM card_sessions WHERE session_key=? AND lifecycle!='deleted'", (key,),
        ).fetchone()) is None:
            raise NotFoundError(f"会话不存在：{identity}")
        record = session_record(db, row)
        # A window function materializes record_json (including all fingerprints)
        # before the CASE can skip it. Number the same stable ordering as we read.
        ordered = db.execute(
            "SELECT i.integration_id,i.status,i.response_closed,i.acknowledged_seq,"
            "m.value_json AS record_json,"
            "CASE WHEN i.status IN ('limited','partial') AND "
            "coalesce(json_extract(i.record_json,'$.requested_stop_reason'),json_extract(i.record_json,'$.stop_reason')) "
            "IN ('task_plan_approval_required','task_plan_created') "
            "THEN json_extract(i.record_json,'$.task_plan_id') END AS plan_creation_id,"
            "json_extract(input.raw_payload,'$.metadata.task_plan_id') AS plan_execution_id,"
            "substr(json_extract(input.raw_payload,'$.text'),1,64) AS plan_prompt,"
            "(SELECT max(seq) FROM context_cards c WHERE c.session_key=i.session_key "
            "AND c.integration_id=i.integration_id) AS last_seq "
            "FROM card_integrations i JOIN card_integration_metadata m USING(integration_id) "
            "LEFT JOIN context_cards input ON input.session_key=i.session_key "
            "AND input.event_key=i.integration_id||':initial' "
            "WHERE i.session_key=? " + ("AND i.integration_id=? " if scoped else "") +
            "ORDER BY i.created_at,i.integration_id", (key, integration_id) if scoped else (key,))
        integrations, saved_records = {}, {}
        for ordinal, row in enumerate(ordered, 1):
            integration = dict(row)
            saved_records[row["integration_id"]] = {
                key: value for key, value in json.loads(integration.pop("record_json")).items() if value is not None
            }
            if scoped:
                # Keep the session ordinal without deserializing unrelated integrations.
                ordinal = db.execute(
                    "SELECT count(*) FROM card_integrations p JOIN card_integrations i "
                    "ON p.session_key=i.session_key WHERE i.integration_id=? "
                    "AND (p.created_at,p.integration_id) <= (i.created_at,i.integration_id)",
                    (integration_id,)).fetchone()[0]
            integration["ordinal"] = ordinal
            integrations[row["integration_id"]] = integration
        plan_runs = _plan_runs(integrations, saved_records)
        if view == "turns":
            rows, anchors, bounds = turn_page(db, key, integrations, saved_records, plan_runs, before, size)
        elif scoped:
            rows, bounds = process_page(db, key, integration_id, integrations.get(integration_id),
                                        saved_records.get(integration_id, {}), before, after, size, tool_seq)
        else:
            before_seq = max(1, int(before)) if before is not None else record["last_seq"] + 1
            rows = db.execute("SELECT card_id,integration_id,seq,raw_kind,raw_level,created_at,raw_payload,"
                              "tool_call_id,event_key FROM context_cards WHERE session_key=? AND seq<? "
                              "ORDER BY seq DESC LIMIT ?", (key, before_seq, size)).fetchall()[::-1]
        first, last = (rows[0]["seq"], rows[-1]["seq"]) if rows else (0, 0)
        pinned = []
        if view == "recovery" and first > 1:
            pinned = [row for row in pending_tools(db, key, first, before)
                      if not saved_records.get(row["integration_id"], {}).get("withdrawn")]
            rows = pinned + rows
        user_messages = []
        if before is None and not scoped:
            inputs = db.execute(
                "SELECT card_id,seq,integration_id,raw_level,raw_payload FROM context_cards WHERE session_key=? "
                "AND raw_kind='user_text' AND raw_level='initial' ORDER BY seq", (key,))
            for row in inputs:
                integration = integrations.get(row["integration_id"], {})
                payload = json.loads(row["raw_payload"])
                if (saved_records.get(row["integration_id"], {}).get("withdrawn")
                        or plan_runs.get(row["integration_id"], {}).get("task_plan_stage") == "execution"
                        or _plan_execution_id(payload.get("text"))
                        or str(payload.get("text") or "").startswith(
                            ("【任务计划连续执行】", "【任务计划自动执行】"))):
                    continue
                user_messages.append(_user_message(
                    service, name, row, integration.get("ordinal", 0), payload))
        # A RAW page can start hundreds of events after its user's input.
        # Include one real input anchor per represented integration without
        # expanding the page or changing its seq cursor.
        page_ids = {row["integration_id"] for row in rows}
        _page_usage(db, key, page_ids, integrations, saved_records, plan_runs)
        initial_cards = {}
        finished_todos = set()
        if page_ids and not scoped:
            placeholders = ",".join("?" for _ in page_ids)
            if view in {"raw", "recovery"}:
                initial_cards = {row["integration_id"]: dict(row) for row in db.execute(
                    "SELECT card_id,integration_id,seq,raw_kind,raw_level,created_at,raw_payload "
                    "FROM context_cards WHERE session_key=? AND seq IN ("
                    "SELECT min(seq) FROM context_cards WHERE session_key=? "
                    f"AND integration_id IN ({placeholders}) AND raw_kind='user_text' "
                    "AND raw_level='initial' GROUP BY integration_id)", (key, key, *page_ids))}
            # Guard JSON parsing with CASE: a session-index scan must never
            # decode the full diagnostics for integrations outside this page.
            finished_todos = {row["integration_id"] for row in db.execute(
                "SELECT i.integration_id FROM card_integrations i JOIN card_sessions s USING(session_key) "
                "WHERE i.session_key=? AND i.generation=s.generation AND i.response_closed=1 "
                f"AND CASE WHEN i.integration_id IN ({placeholders}) THEN "
                "json_extract(i.record_json,'$.withdrawn') IS NOT 1 "
                "AND json_type(i.record_json,'$.todo_board')='object' END", (key, *page_ids))}
        executions = {}
        ids = {row["tool_call_id"] for row in rows if row["tool_call_id"]}
        if ids:
            placeholders = ",".join("?" for _ in ids)
            executions = {row["execution_id"]: dict(row) for row in db.execute(
                "SELECT t.execution_id,t.status,t.execution_live,t.last_result_seq FROM card_tool_executions t "
                "JOIN card_integrations i USING(integration_id) "
                f"WHERE i.session_key=? AND t.tool_call_id IN ({placeholders}) "
                + ("AND t.integration_id=?" if scoped else ""), (key, *ids, *((integration_id,) if scoped else ())))}
    sources = MediaSources(service.root, name, identity) if source == "web" else None
    messages, metrics, traces, cards = [], {}, {}, []
    for row in rows:
        payload, integration = json.loads(row["raw_payload"]), integrations.get(row["integration_id"])
        if integration is None:
            # Direct storage fixtures may not have runtime metadata; RAW remains
            # inspectable without inventing a completed integration.
            integration = {"ordinal": 0, "status": "unknown", "record_json": "{}"}
        number, iid = integration["ordinal"], row["integration_id"]
        saved = saved_records.get(iid, {})
        card = {key: row[key] for key in ("card_id", "integration_id", "seq", "raw_kind",
                                         "raw_level", "created_at")}
        cards.append(card)
        if iid not in metrics:
            guidance = saved.get("guidance_details") or []
            if iid in anchors or view == "tool":
                guidance = []
            elif view == "process":
                guidance = [{k: v for k, v in detail.items() if k in {"id", "ok", "status"}}
                            for detail in guidance if isinstance(detail, dict)]
            metrics[iid] = {
                "integration_number": number, "integration_id": iid, "usage": saved.get("usage", {}),
                "elapsed_ms": saved.get("elapsed_ms", 0), "tool_calls": saved.get("tool_calls", 0),
                "guidance": [], "guidance_details": guidance,
                "status": integration["status"], "cancelled": integration["status"] == "cancelled",
                "artifacts": [], "media_inputs": media_inputs(service.root, name, saved.get("media_inputs"), final=True),
                "withdrawn": bool(saved.get("withdrawn")),
                "response_closed": bool(integration.get("response_closed")),
                "has_todo": iid in finished_todos,
                "last_seq": integration.get("last_seq") or 0,
                "acknowledged_seq": integration.get("acknowledged_seq") or 0,
                **anchors.get(iid, {}), **plan_runs.get(iid, {}),
            }
        metric = metrics[iid]
        if iid in initial_cards and "initial_card" not in metric:
            initial = initial_cards[iid]
            metric["initial_card"] = {
                field: initial[field] for field in (
                    "card_id", "integration_id", "seq", "raw_kind", "raw_level", "created_at")}
            metric["initial_card"]["message"] = _user_message(
                service, name, initial, number, json.loads(initial["raw_payload"]))
        trace = traces.setdefault(iid, {"integration_number": number, "integration_id": iid, "reasoning": "", "tools": {}})
        common = {"integration_id": iid, "seq": row["seq"], "card_id": row["card_id"],
                  "level": row["raw_level"], "integration_number": number}
        if row["raw_kind"] in {"user_text", "agent_text"}:
            message = {**common, "role": "user" if row["raw_kind"] == "user_text" else "assistant",
                       "content": str(payload.get("text") or "")}
            if row["raw_kind"] == "user_text":
                message = _user_message(service, name, row, number, payload)
                if row["raw_level"] == "guidance":
                    message["guidance_id"] = payload.get("guidance_id", "")
                    metric["guidance"].append(message["content"])
            else:
                if view == "process" and row["hide_text"]:
                    message["content"] = ""
                message["reasoning"] = "" if iid in anchors else str(payload.get("reasoning") or "")
                if view == "raw":
                    trace["reasoning"] += message["reasoning"]
                # Read-only projection: expose the reasoning item identity that
                # already exists in RAW so history groups cards the same way the
                # live reducer does. Never rewrite SQLite, never leak provider_state.
                reasoning_items: list[dict[str, str]] = []
                card_response_id = payload.get("response_id")
                card_request_id = payload.get("request_id")
                for output in (() if iid in anchors else payload.get("provider_output") or []):
                    if not isinstance(output, dict) or output.get("type") != "reasoning":
                        continue
                    parts = output.get("content") or output.get("summary") or ""
                    if isinstance(parts, list):
                        text = "".join(
                            str(block.get("text") or "") for block in parts if isinstance(block, dict))
                    else:
                        text = str(parts)
                    if not text:
                        continue
                    item: dict[str, str] = {"content": text}
                    item_id = output.get("id")
                    if isinstance(item_id, str) and item_id:
                        item["item_id"] = item_id
                    # response_id / request_id live on the card payload, not on
                    # the projected reasoning item.
                    if isinstance(card_response_id, str) and card_response_id:
                        item["response_id"] = card_response_id
                    if isinstance(card_request_id, str) and card_request_id:
                        item["request_id"] = card_request_id
                    reasoning_items.append(item)
                if reasoning_items:
                    message["reasoning_items"] = reasoning_items
                if payload.get("retry_snapshot"):
                    message["retry_snapshot"] = True
                for output in payload.get("provider_output") or []:
                    if isinstance(output, dict):
                        for block in output.get("content") or []:
                            if isinstance(block, dict) and block.get("artifact"):
                                metric["artifacts"].extend(_artifacts(service, name, [block["artifact"]]))
            card["message"] = message
            messages.append(message)
        elif row["raw_kind"] in {"tool_call", "tool_result"}:
            original = payload if row["raw_kind"] == "tool_call" else payload["original_call"]
            eid, call_id = payload["execution_id"], row["tool_call_id"]
            state = payload.get("execution") or {}
            displayed_eid = state.get("original_execution_id") or eid
            # Older service exits remain RAW for pagination, without a tool card.
            if (row["event_key"] == f"shell-result:{eid}"
                    and original.get("arguments", {}).get("completion_mode") == "detached"
                    and state.get("status") != "cancelled" and displayed_eid == eid):
                continue
            execution = executions.get(eid, {})
            if (execution.get("status") == "interrupted_unknown"
                    and (saved.get("recovery") or {}).get("tools_detached")):
                # Retain RAW sequence/cursors and audit facts, without rendering
                # the abandoned call or its recovery notice as a tool card.
                continue
            result = payload.get("result")
            # Latest durable execution truth supersedes an older timeout notice.
            # The historical receipt remains RAW, including its original status.
            state = execution or state
            if view == "recovery" and before is not None and (execution.get("last_result_seq") or 0) >= before:
                state = payload.get("execution") or {"status": "running", "execution_live": True}
            live = bool(state.get("execution_live", False))
            if state.get("status") == "cancelled":
                status = "cancelled"
            elif state.get("status") == "stop_exit_unconfirmed" or (
                live and saved.get("stop_reason") == "stop_exit_unconfirmed"
                and state.get("status") in {"running", "cancelling"}
            ):
                status = "stop_exit_unconfirmed"
            elif state.get("status") == "cancelling":
                status = "cancelling"
            elif live:
                status = ("timed_out_running" if state.get("status") in {
                    "timed_out_running", "interrupted_unknown"} else "running")
            elif state.get("status") == "handed_off":
                status = "handed_off"
            else:
                status = ("success" if state.get("status") in {"completed", "duplicate_reused"}
                          and isinstance(result, dict) and result.get("ok") is True else "error")
            previous = trace["tools"].get(displayed_eid)
            if row["raw_kind"] == "tool_call" and previous:
                continue
            body = (result.get("result") if isinstance(result, dict) and "result" in result
                    else result if isinstance(result, dict) else {})
            attached = []
            if original["name"] == "attach_media":
                arguments = original.get("arguments", {})
                attached = media_inputs(
                    service.root, name, body.get("assets") if isinstance(body, dict) else [],
                    paths=arguments.get("paths") if not metric["withdrawn"] else None, call_id=call_id,
                    sources=sources if not metric["withdrawn"] else None,
                    final=bool(integration.get("response_closed")))
                # Accepted model-request delivery evidence wins over the queued
                # receipt; no argument or tool success can fabricate inclusion.
                saved_media = {item["asset_id"]: item for item in metric["media_inputs"]
                               if item.get("tool_call_id") == call_id}
                for item in attached:
                    saved_item = saved_media.get(item["asset_id"])
                    if saved_item is None and isinstance(body, dict):
                        # Older queues shared one attachment across calls with equal bytes.
                        saved_item = next((row for row in metric["media_inputs"]
                                           if row["asset_id"] == item["asset_id"] and row["attachment_id"]
                                           and row["attachment_id"] == body.get("attachment_id")), None)
                    if saved_item is not None:
                        # Delivery status is durable; location is re-evaluated from this receipt.
                        if item["scope"] == "external" and item["available"]:
                            saved_item["available"] = True
                        item.update(saved_item, tool_call_id=call_id)
            visible_original = stop_snapshot_arguments(original)
            # Keep rich plan and media projections. Ordinary receipts are fetched
            # on expansion by integration + sequence and checked by execution ID.
            summary = view == "process" or (
                view == "recovery" and result is not None
                and original["name"] not in {"attach_media", "subagent_dispatch"}
                and not (isinstance(body, dict) and ("plan" in body or "plan_id" in body)))
            tool = {
                "call_id": call_id, "execution_id": displayed_eid, "name": original["name"], "status": status,
                "seq": row["seq"], "elapsed_ms": state.get(
                    "duration_ms", (payload.get("execution") or {}).get("duration_ms", 0)),
                "arguments_text": "" if summary else _tool_text_preview(visible_original["arguments"])[0],
                "arguments_truncated": False, "result_text": _tool_text_preview(result)[0] if result is not None and not summary else "",
                "result_truncated": False, "original_call": visible_original,
                "artifacts": _artifacts(service, name, body.get("artifacts") if isinstance(body, dict) else None),
                "media_inputs": attached,
            }
            if summary:
                tool_summary(tool, visible_original, result, row["detail_seq"] if view == "process" else row["seq"])
            card["tool"] = tool
            trace["tools"][displayed_eid] = tool
    # A page can contain the delivery audit without the tool card itself.
    for metric in metrics.values():
        if sources and not metric["withdrawn"]:
            for asset in metric["media_inputs"]:
                if asset["scope"] == "external" and not asset["available"] and asset["asset_id"]:
                    asset["available"] = sources.resolve(asset, []) is not None
    if view == "raw":
        for trace in traces.values():
            trace["tools"] = list(trace["tools"].values())
    return {
        **({"pending_tools": cards[:len(pinned)]} if pinned else {}),
        "user": name, "source": source, "session_id": identity, "engine": "cardstream",
        "state": record["lifecycle"],
        "messages": messages, "cards": cards[len(pinned):] if pinned else cards, "integrations": list(metrics.values()),
        "integration_traces": list(traces.values()) if view == "raw" else [],
        **({"user_messages": user_messages} if before is None and not scoped else {}),
        "pagination": {"limit": size, "total_cards": record["last_seq"], "first_seq": first, "last_seq": last,
                       "integration_count": record["integration_count"],
                       "first_integration_number": min((m["integration_number"] for m in metrics.values()), default=0),
                       "last_integration_number": max((m["integration_number"] for m in metrics.values()), default=0),
                       "has_more_before": first > 1, "next_before": first if first > 1 else None,
                       "cursor_unit": "raw_seq", **bounds},
    }
