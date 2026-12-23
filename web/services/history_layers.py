"""Read-only projections over the existing CardStream snapshot."""

import json

from web.errors import InvalidRequestError, NotFoundError


_COLUMNS = "card_id,integration_id,seq,raw_kind,raw_level,created_at,raw_payload,tool_call_id,event_key"


def _reply(db, key, iid):
    """A terminal flag alone is never a final answer. Keep the actual RAW level."""
    for level in ("final", "interim"):
        row = db.execute(
            f"SELECT {_COLUMNS} FROM context_cards WHERE session_key=? AND integration_id=? "
            "AND raw_kind='agent_text' AND raw_level=? ORDER BY seq DESC LIMIT 1",
            (key, iid, level)).fetchone()
        if row and str(json.loads(row["raw_payload"]).get("text") or "").strip():
            return row
    return None


def _has_reasoning(row):
    payload = json.loads(row["raw_payload"])
    return bool(payload.get("reasoning")) or any(
        isinstance(item, dict) and item.get("type") == "reasoning"
        and (item.get("content") or item.get("summary")) for item in payload.get("provider_output") or [])


def turn_page(db, key, integrations, saved, plans, before, size):
    """Page by integration ordinal, never by the number of tools in a reply."""
    stop = len(integrations) if before is None else min(len(integrations), before - 1)
    ids = list(integrations)[max(0, stop - size):stop]
    first = stop - len(ids) + 1 if ids else 0
    bounds = dict(cursor_unit="integration", first_integration_number=first,
                  last_integration_number=stop if ids else 0, has_more_before=first > 1,
                  next_before=first if first > 1 else None)
    rows, anchors = [], {}
    for iid in ids:
        state = integrations[iid]
        if saved[iid].get("withdrawn"):
            continue
        initial = db.execute(
            f"SELECT {_COLUMNS} FROM context_cards WHERE session_key=? AND integration_id=? "
            "AND raw_kind='user_text' AND raw_level='initial' ORDER BY seq LIMIT 1", (key, iid)).fetchone()
        reply = _reply(db, key, iid)
        normal = (iid not in plans and state["response_closed"] and state["status"] == "completed"
                  and initial and reply and initial["seq"] < reply["seq"] and reply["raw_level"] == "final")
        if not normal:
            # Preserve short live/failed/plan turns as-is. Never let a single
            # exceptional turn make an otherwise bounded page read all RAW.
            overflow = db.execute(
                "SELECT 1 FROM context_cards WHERE session_key=? AND integration_id=? LIMIT 1 OFFSET 40",
                (key, iid)).fetchone()
            if not overflow:
                rows.extend(db.execute(
                    f"SELECT {_COLUMNS} FROM context_cards WHERE session_key=? AND integration_id=? ORDER BY seq",
                    (key, iid)))
                continue
        if not initial:
            initial = db.execute(
                f"SELECT {_COLUMNS} FROM context_cards WHERE session_key=? AND integration_id=? ORDER BY seq LIMIT 1",
                (key, iid)).fetchone()
        if not initial:
            continue
        rows.append(initial)
        if reply and reply["seq"] != initial["seq"]:
            rows.append(reply)
        has_steps = not normal or not reply or _has_reasoning(reply) or bool(db.execute(
            "SELECT 1 FROM context_cards WHERE session_key=? AND integration_id=? AND seq NOT IN (?,?) LIMIT 1",
            (key, iid, initial["seq"], reply["seq"])).fetchone())
        anchors[iid] = {"has_process": has_steps}
        if reply and reply["raw_level"] == "final":
            anchors[iid]["final_seq"] = reply["seq"]
    return sorted(rows, key=lambda row: row["seq"]), anchors, bounds


def pending_tools(db, key, first, before):
    """Pin calls outside the frozen RAW tail without moving its paging cursor."""
    # A receipt can land between reading the run snapshot and reading history.
    # In that case the call was pending at the watermark; replay supplies its result.
    return db.execute(
        "SELECT c.card_id,c.integration_id,c.seq,c.raw_kind,c.raw_level,c.created_at,"
        "c.raw_payload,c.tool_call_id,c.event_key FROM card_integrations i "
        "JOIN card_tool_executions t ON t.integration_id=i.integration_id "
        "JOIN context_cards c ON c.session_key=i.session_key AND c.integration_id=i.integration_id "
        "AND c.event_key=t.execution_id||':call' "
        "WHERE i.session_key=? AND i.response_closed=0 AND c.raw_kind='tool_call' AND c.seq<? "
        "AND (t.execution_live=1 OR t.last_result_seq>=?) "
        "AND (t.last_result_seq IS NULL OR t.last_result_seq<? OR t.last_result_seq>=?) "
        "ORDER BY c.seq DESC LIMIT 100", (key, first, before, first, before)).fetchall()[::-1]


def process_page(db, key, iid, state, saved, before, after, size, tool_seq):
    """One call is one row, even when its receipt is many pages away."""
    if not state or saved.get("withdrawn"):
        raise NotFoundError("该轮处理过程不可用")
    if before is not None and after is not None:
        raise InvalidRequestError("不能同时指定两个分页方向")
    if tool_seq is not None:
        row = db.execute(
            f"SELECT {_COLUMNS} FROM context_cards WHERE session_key=? AND integration_id=? AND seq=? "
            "AND raw_kind IN ('tool_result','tool_call')", (key, iid, tool_seq)).fetchone()
        if not row:
            raise NotFoundError("工具记录不存在")
        return [row], {}
    reply = _reply(db, key, iid)
    reply_seq = reply["seq"] if reply else 0
    skip = reply_seq if reply and not _has_reasoning(reply) else 0
    reverse = before is not None
    boundary = "c.seq<?" if reverse else "c.seq>?"
    order = "DESC" if reverse else "ASC"
    # Follow the receipt by its indexed coordinates, not by adjacency. Keep
    # legacy result-only cards when there is no originating call.
    page = db.execute(
        "SELECT c.seq AS position,CASE WHEN c.raw_kind='tool_call' THEN coalesce(receipt.seq,("
        "SELECT r.seq FROM context_cards r WHERE r.session_key=c.session_key "
        "AND r.tool_call_id=c.tool_call_id AND r.integration_id=c.integration_id AND r.raw_kind='tool_result' "
        "AND coalesce(r.event_key,'') NOT LIKE 'shell-result:%' ORDER BY r.seq DESC LIMIT 1),c.seq) "
        "ELSE c.seq END AS detail_seq FROM context_cards c "
        "LEFT JOIN card_tool_executions e ON e.integration_id=c.integration_id AND e.tool_call_id=c.tool_call_id "
        "LEFT JOIN context_cards receipt ON receipt.session_key=c.session_key "
        "AND receipt.integration_id=c.integration_id AND receipt.seq=e.last_result_seq "
        "AND receipt.raw_kind='tool_result' AND receipt.tool_call_id=c.tool_call_id "
        f"WHERE c.session_key=? AND c.integration_id=? AND {boundary} AND c.seq!=? "
        "AND NOT (c.raw_kind='user_text' AND c.raw_level IS 'initial') "
        # A job exit can share its call ID with the initial launch while
        # having its own execution ID. Preserve that separate timeline entry.
        "AND (c.raw_kind!='tool_result' OR (c.event_key LIKE 'shell-result:%' "
        "AND c.seq IS NOT receipt.seq AND json_extract(c.raw_payload,'$.execution.original_execution_id') IS NULL) "
        "OR NOT EXISTS (SELECT 1 FROM context_cards a WHERE "
        "a.session_key=c.session_key AND a.tool_call_id=c.tool_call_id AND a.integration_id=c.integration_id "
        "AND a.raw_kind='tool_call')) "
        f"ORDER BY c.seq {order} LIMIT ?", (key, iid, before if reverse else after or 0, skip, size + 1)).fetchall()
    more = len(page) > size
    selected = page[:size]
    if reverse:
        selected.reverse()
    rows = []
    if selected:
        positions = [item["detail_seq"] for item in selected]
        marks = ",".join("?" for _ in positions)
        by_seq = {row["seq"]: row for row in db.execute(
            f"SELECT {_COLUMNS} FROM context_cards WHERE session_key=? AND integration_id=? "
            f"AND seq IN ({marks})", (key, iid, *positions))}
        for item in selected:
            row = dict(by_seq[item["detail_seq"]])
            row["hide_text"] = row["seq"] == reply_seq
            row["detail_seq"] = row["seq"]
            row["seq"] = item["position"]
            rows.append(row)
    return rows, dict(has_more_before=more if reverse else bool(after),
                      has_more_after=bool(before) if reverse else more)


def tool_summary(tool, original, result, detail_seq):
    """The list never transports a raw payload disguised as a preview."""
    args = original["arguments"]
    brief = {}
    if isinstance(args, dict):
        for name, value in list(args.items())[:8]:
            if isinstance(value, str):
                brief[name] = value[:128]
            elif isinstance(value, (int, float, bool)) or value is None:
                brief[name] = value
    tool.pop("original_call", None)
    tool.update(detail_seq=detail_seq, arguments_text=json.dumps(brief, ensure_ascii=False),
                arguments_truncated=brief != args, result_text="", result_truncated=True)
    if original["name"] in {"subagent_dispatch", "shell"} and isinstance(result, dict):
        body = result.get("result", result)
        if isinstance(body, dict):
            links = {k: v for k, v in body.items() if k in {"task_id", "job_id"} and isinstance(v, str)}
            if links:
                tool["result_text"] = json.dumps(links)
