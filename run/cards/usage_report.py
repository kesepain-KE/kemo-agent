"""Beijing calendar windows over the user's numeric ledger, independent of chat lifetime."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json

from run.cards import usage
from run.cards.schema import read_connection
from run.config import user_dir
from run.infra import storage_paths

DIMENSIONS = {"session": "session_key", "turn": "integration_id", "agent": "agent",
              "task": "task_id", "root": "root_execution_id", "tool": "tool", "call": "call_key",
              "execution": "execution_id", "model": "model", "purpose": "purpose", "request": "event_id"}
PERIODS = {"today": 1, "7d": 7, "30d": 30, "year": 365, "all": 0}
_SYNTHETIC_SET = frozenset(usage.SYNTHETIC_STATUSES) | {"planned"}


def _metrics(row):
    data = {field: row[field] or 0 for field in usage.COUNTERS}
    base = data["cache_base"]
    data.update(cache_rate=round(100 * data["cached_tokens"] / base, 2) if base else 0.0,
                estimated=bool(data["estimated_count"]))
    return data


def _series(db, today, period, where, params, events, totals_table):
    days = PERIODS[period]
    first = today - timedelta(days=days - 1) if days else today
    if not days:
        earliest = db.execute(f"SELECT min(bucket) FROM {totals_table} WHERE axis='hour'").fetchone()[0]
        if earliest:
            first = min(today, date.fromisoformat(earliest[:10]))
    span = (today - first).days + 1
    unit = ("hour" if span == 1 else "day" if span <= 31 else
            "month" if today.year - first.year <= 5 else "year")
    length = {"hour": 13, "day": 10, "month": 7, "year": 4}[unit]
    start, end = first.isoformat(), (today + timedelta(days=1)).isoformat()
    sql = (f"FROM {events} WHERE occurred_at>=? AND occurred_at<?" + where if where else
           f"FROM {totals_table} WHERE axis='hour' AND bucket>=? AND bucket<?")
    column = "occurred_at" if where else "bucket"
    rows = db.execute(f"SELECT substr({column},1,{length}) AS stamp,{usage.SUMS} {sql} GROUP BY stamp",
                      (start, end, *params))
    points = {row["stamp"]: _metrics(row) for row in rows}
    if unit == "hour":
        labels = [f"{start}T{hour:02}" for hour in range(24)]
    elif unit == "day":
        labels = [(first + timedelta(days=n)).isoformat() for n in range(span)]
    elif unit == "month":
        labels = [f"{i // 12:04}-{i % 12 + 1:02}" for i in range(
            first.year * 12 + first.month - 1, today.year * 12 + today.month)]
    else:
        labels = [str(year) for year in range(first.year, today.year + 1)]
    empty = _metrics(dict.fromkeys(usage.COUNTERS, 0))
    series = [points.get(label, empty) for label in labels]
    totals = _metrics({key: sum(point[key] for point in series) for key in usage.COUNTERS})
    return {**totals, "date": today.isoformat(), "timezone": "Asia/Shanghai", "start": start,
            "unit": unit, "labels": labels, "trend": [point["total_tokens"] for point in series],
            "hourly": series}


_COLUMNS = ",".join(usage.COUNTERS)
_RANK = "total_tokens DESC,tool_count DESC,id"
_VISIBLE = "(SELECT session_key AS visible_key FROM card_sessions WHERE lifecycle!='deleted')"
_SESSION_JOIN = f"LEFT JOIN {_VISIBLE} AS s ON s.visible_key=e.session_key"


def _sessions(db, totals, events, limit, offset, has_sessions):
    # Session projections already include every direct and delegated request.
    # The remainder includes hidden sessions and anonymous jobs. Only look up timestamps
    # for this page, never regroup all retained events for an unfiltered ranking.
    join = f"JOIN {_VISIBLE} AS s ON s.visible_key=bucket" if has_sessions else ""
    visible = f"FROM usage_totals {join} WHERE axis='session'"
    active = db.execute(f"SELECT {usage.SUMS} {visible}").fetchone()
    other = tuple(totals[k] - (active[k] or 0) for k in usage.COUNTERS)
    sql = (f"SELECT bucket AS id,{_COLUMNS} {visible} "
           "AND (request_count OR tool_count OR estimated_count OR total_tokens)")
    if any(other):
        sql += " UNION ALL SELECT ''," + ",".join("?" for _ in other)
    rows = db.execute(f"{sql} ORDER BY {_RANK} LIMIT ? OFFSET ?", (*(other if any(other) else ()), limit, offset))
    result = []
    for row in rows:
        if has_sessions and not row["id"]:
            when = db.execute(
                f"SELECT max(occurred_at) FROM {events} AS e {_SESSION_JOIN} WHERE s.visible_key IS NULL"
            ).fetchone()[0]
        else:
            when = db.execute(f"SELECT max(occurred_at) FROM {events} WHERE session_key=?", (row["id"],)).fetchone()[0]
        result.append({**dict(row), "last_seen": when})
    return result


def _grouped(db, dimension, totals, end, where, params, page, page_size, events, *, has_sessions):
    column = DIMENSIONS[dimension]
    limit, offset = page_size + 1, (page - 1) * page_size
    if dimension == "session" and not where and not db.execute(
        f"SELECT 1 FROM {events} WHERE occurred_at<? OR occurred_at>=? LIMIT 1", (totals["start"], end)
    ).fetchone():
        return _sessions(db, totals, events, limit, offset, has_sessions)
    if dimension == "session" and has_sessions:
        events = f"{events} AS e {_SESSION_JOIN}"
        column = "coalesce(s.visible_key,'')"
    if dimension in ("agent", "task", "tool", "call", "execution", "model"):
        where += f" AND {column}!=''"
    args = (totals["start"], end, *params, limit, offset)
    if dimension == "request":
        # Each request already has one unique receipt. Avoid a GROUP BY and a
        # sort of the entire ledger to show a single chronological page.
        return db.execute(
            f"SELECT event_id AS id,occurred_at AS last_seen,{_COLUMNS},session_key,integration_id,"
            f"root_execution_id,task_id,parent_id,call_key,execution_id,agent,tool,model,purpose,state,kind "
            f"FROM {events} WHERE occurred_at>=? AND occurred_at<? AND kind!='tool'{where} "
            "ORDER BY occurred_at DESC,event_id LIMIT ? OFFSET ?", args,
        ).fetchall()
    extra = {
        "task": ",max(agent) AS agent,max(root_execution_id) AS root_execution_id,max(parent_id) AS parent_id",
        "call": ",max(tool) AS tool,max(execution_id) AS execution_id",
        "execution": ",max(tool) AS tool,max(root_execution_id) AS root_execution_id",
    }.get(dimension, "")
    order = "last_seen DESC,id" if dimension in ("call", "execution", "turn") else _RANK
    return db.execute(
        f"SELECT {column} AS id,max(occurred_at) AS last_seen,{usage.SUMS}{extra} FROM {events} "
        f"WHERE occurred_at>=? AND occurred_at<?{where} GROUP BY {column} "
        f"ORDER BY {order} LIMIT ? OFFSET ?", args,
    ).fetchall()


def _entries(source, rows, dimension):
    # Never load an entire conversation or a tool argument to render a label.
    titles = {}
    for row in rows:
        item = {**dict(row), **_metrics(row)}
        key = row["id"] if dimension == "session" else item.pop("session_key", "")
        if key and source:
            channel, session = json.loads(key)
            if key not in titles:
                title = source.execute(
                    "SELECT json_extract(record_json,'$.title') FROM card_sessions "
                    "WHERE session_key=? AND lifecycle!='deleted'", (key,),
                ).fetchone()
                titles[key] = (title[0] if title else None) or session
            item.update(source=channel, session_id=session, title=titles[key])
        yield item


def _event_sources(db, root, user):
    main_sql, main_complete = usage.events_select_sql(db, "main")
    totals_table = "usage_totals"
    if usage.attach_background(db, root, user):
        jobs_sql, _ = usage.events_select_sql(db, "jobs")
        events = f"({main_sql} UNION ALL {jobs_sql})"
        totals_table = "(SELECT * FROM main.usage_totals UNION ALL SELECT * FROM jobs.usage_totals)"
    else:
        events = "usage_events" if main_complete else f"({main_sql})"
    return events, totals_table


def report(root, user, *, now=None, period="today", dimension="", page=1, page_size=15, filters=None):
    today = (now or datetime.now(usage.BEIJING)).astimezone(usage.BEIJING).date()
    filters = filters or {}
    params, where = [], ""
    for axis, value in filters.items():
        if value is not None:
            where += f" AND {DIMENSIONS[axis]}=?"
            params.append(value)
    with read_connection(root, user) as source, usage.projections(source) as db:
        events, totals_table = _event_sources(db, root, user)
        if not db.in_transaction:
            db.execute("BEGIN")
        totals = _series(db, today, period, where, params, events, totals_table)
        if not dimension:
            return totals
        end = (today + timedelta(days=1)).isoformat()
        # v9/v10 projections already exclude hidden sessions; job-only projections have no session table.
        entries = _grouped(db, dimension, totals, end, where, params, page, page_size, events,
                           has_sessions=db is source)
        rows = list(_entries(source, entries[:page_size], dimension))
        more = len(entries) > page_size
        return {"tokens": totals, "dimension": dimension, "period": period,
                "page": page, "page_size": page_size, "more": more, "rows": rows}


def root_execution_report(root, user, root_execution_id: str) -> dict:
    """Single-query root total and disjoint branch breakdown (main + children)."""
    with read_connection(root, user) as source, usage.projections(source) as db:
        events, _ = _event_sources(db, root, user)
        if not db.in_transaction:
            db.execute("BEGIN")
        rows = db.execute(
            f"WITH branches AS ("
            f"SELECT root_execution_id,task_id,max(parent_id) AS parent_id,"
            f"CASE WHEN max(agent)='' THEN 'main' ELSE max(agent) END AS branch_agent,"
            f"{usage.SUMS},min(occurred_at) AS started_at,max(occurred_at) AS last_seen "
            f"FROM {events} WHERE root_execution_id=? GROUP BY root_execution_id,task_id"
            f") SELECT b.*,sum(total_tokens) OVER (PARTITION BY root_execution_id) AS root_total_tokens,"
            f"CASE WHEN sum(total_tokens) OVER (PARTITION BY root_execution_id)>0 "
            f"THEN round(100.0*total_tokens/sum(total_tokens) OVER (PARTITION BY root_execution_id),2) "
            f"ELSE 0.0 END AS token_share_pct "
            f"FROM branches b ORDER BY total_tokens DESC,tool_count DESC,task_id ASC",
            (root_execution_id,),
        ).fetchall()
    branches = []
    totals = dict.fromkeys(usage.COUNTERS, 0)
    for row in rows:
        item = {**dict(row), **_metrics(row)}
        branches.append(item)
        for field in usage.COUNTERS:
            totals[field] += item[field]
    return {
        "root_execution_id": root_execution_id,
        "totals": _metrics(totals),
        "branches": branches,
    }


def classify_tool_link(execution_row, usage_rows) -> str:
    """Classify linkage state between card_tool_executions and usage_events."""
    if execution_row is not None and usage_rows:
        return "linked"
    if execution_row is not None:
        status = str(execution_row["status"] or "")
        started_at = str(execution_row["started_at"] or "")
        if not started_at or status in _SYNTHETIC_SET:
            return "synthetic_unlaunched"
        return "unlinked_execution"
    if usage_rows:
        sample = usage_rows[0]
        if not sample["session_key"] and not sample["integration_id"] and not sample["execution_id"]:
            return "direct_or_purged"
        if sample["agent"] and sample["task_id"]:
            return "subagent_private_store"
        if not sample["execution_id"]:
            return "legacy_pre_v12"
        return "orphan_usage"
    return "missing"


def slowest_tool_executions(root, user, *, root_execution_id: str = "", limit: int = 20) -> list[dict]:
    """Rank completed tool executions by duration with pre-aggregated direct usage (no 1:N fan-out)."""
    limit = max(1, min(int(limit), 200))
    with read_connection(root, user) as source:
        if source is None:
            return []
        with usage.projections(source) as db:
            events, _ = _event_sources(db, root, user)
            if not db.in_transaction:
                db.execute("BEGIN")
            if db is not source:
                # Pre-v11 read-only archive: usage_events lives in temporary projection DB.
                usage_rows = db.execute(
                    f"SELECT execution_id,max(root_execution_id) AS root_execution_id,"
                    f"max(task_id) AS task_id,max(parent_id) AS parent_id,max(agent) AS agent,"
                    f"max(tool) AS tool,{usage.SUMS} FROM {events} "
                    f"WHERE execution_id!=''{' AND root_execution_id=?' if root_execution_id else ''} "
                    f"GROUP BY execution_id",
                    (root_execution_id,) if root_execution_id else (),
                ).fetchall()
                usage_by_exec = {row["execution_id"]: dict(row) for row in usage_rows}
                if root_execution_id and not usage_by_exec:
                    return []
                tool_rows = source.execute(
                    "SELECT t.execution_id,t.integration_id,t.tool_call_id,"
                    "json_extract(t.original_call,'$.name') AS tool_name,"
                    "t.status,t.execution_live,t.started_at,t.finished_at,"
                    "round((julianday(t.finished_at)-julianday(t.started_at))*86400000.0,1) AS duration_ms,"
                    "coalesce(json_extract(i.record_json,'$.root_execution_id'),'') AS integration_root "
                    "FROM card_tool_executions t JOIN card_integrations i USING(integration_id) "
                    "WHERE t.started_at!='' AND t.finished_at IS NOT NULL AND t.finished_at!='' "
                    "ORDER BY duration_ms DESC,t.execution_id ASC"
                ).fetchall()
                results = []
                for row in tool_rows:
                    u = usage_by_exec.get(row["execution_id"])
                    if root_execution_id and u is None:
                        continue
                    results.append({
                        "execution_id": row["execution_id"], "integration_id": row["integration_id"],
                        "tool_call_id": row["tool_call_id"],
                        "tool_name": (u["tool"] if u and u["tool"] else row["tool_name"]) or "",
                        "status": row["status"], "execution_live": row["execution_live"],
                        "started_at": row["started_at"], "finished_at": row["finished_at"],
                        "duration_ms": row["duration_ms"],
                        "root_execution_id": (u["root_execution_id"] if u else row["integration_root"]) or "",
                        "task_id": (u["task_id"] if u else "") or "",
                        "parent_id": (u["parent_id"] if u else "") or "",
                        "branch_agent": (u["agent"] if u and u["agent"] else "main"),
                        "tool_count": u["tool_count"] if u else 0,
                        "direct_request_count": u["request_count"] if u else 0,
                        "direct_total_tokens": u["total_tokens"] if u else 0,
                    })
                    if len(results) >= limit:
                        break
                return results
            if root_execution_id:
                rows = db.execute(
                    f"WITH tool_usage AS ("
                    f"SELECT execution_id,max(root_execution_id) AS root_execution_id,"
                    f"max(task_id) AS task_id,max(parent_id) AS parent_id,max(agent) AS agent,"
                    f"max(tool) AS tool,{usage.SUMS} FROM {events} "
                    f"WHERE root_execution_id=? AND execution_id!='' GROUP BY execution_id"
                    f") SELECT t.execution_id,t.integration_id,t.tool_call_id,"
                    f"coalesce(nullif(u.tool,''),json_extract(t.original_call,'$.name')) AS tool_name,"
                    f"t.status,t.execution_live,t.started_at,t.finished_at,"
                    f"round((julianday(t.finished_at)-julianday(t.started_at))*86400000.0,1) AS duration_ms,"
                    f"u.root_execution_id,u.task_id,u.parent_id,"
                    f"CASE WHEN u.agent='' THEN 'main' ELSE u.agent END AS branch_agent,"
                    f"u.tool_count,u.request_count AS direct_request_count,u.total_tokens AS direct_total_tokens "
                    f"FROM tool_usage u JOIN card_tool_executions t ON t.execution_id=u.execution_id "
                    f"WHERE t.started_at!='' AND t.finished_at IS NOT NULL AND t.finished_at!='' "
                    f"ORDER BY duration_ms DESC,t.execution_id ASC LIMIT ?",
                    (root_execution_id, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    f"WITH tool_usage AS ("
                    f"SELECT execution_id,max(root_execution_id) AS root_execution_id,"
                    f"max(task_id) AS task_id,max(parent_id) AS parent_id,max(agent) AS agent,"
                    f"max(tool) AS tool,{usage.SUMS} FROM {events} "
                    f"WHERE execution_id!='' GROUP BY execution_id"
                    f") SELECT t.execution_id,t.integration_id,t.tool_call_id,"
                    f"coalesce(nullif(u.tool,''),json_extract(t.original_call,'$.name')) AS tool_name,"
                    f"t.status,t.execution_live,t.started_at,t.finished_at,"
                    f"round((julianday(t.finished_at)-julianday(t.started_at))*86400000.0,1) AS duration_ms,"
                    f"coalesce(u.root_execution_id,json_extract(i.record_json,'$.root_execution_id'),'') AS root_execution_id,"
                    f"coalesce(u.task_id,'') AS task_id,coalesce(u.parent_id,'') AS parent_id,"
                    f"CASE WHEN coalesce(u.agent,'')='' THEN 'main' ELSE u.agent END AS branch_agent,"
                    f"coalesce(u.tool_count,0) AS tool_count,"
                    f"coalesce(u.request_count,0) AS direct_request_count,"
                    f"coalesce(u.total_tokens,0) AS direct_total_tokens "
                    f"FROM card_tool_executions t JOIN card_integrations i ON i.integration_id=t.integration_id "
                    f"LEFT JOIN tool_usage u ON u.execution_id=t.execution_id "
                    f"WHERE t.started_at!='' AND t.finished_at IS NOT NULL AND t.finished_at!='' "
                    f"ORDER BY duration_ms DESC,t.execution_id ASC LIMIT ?",
                    (limit,),
                ).fetchall()
    return [dict(row) for row in rows]


def tool_execution_attribution(root, user, *, execution_id: str = "", call_key: str = "") -> dict:
    """Bidirectional lookup between card_tool_executions and usage_events."""
    if not execution_id and not call_key:
        raise ValueError("必须提供 execution_id 或 call_key")
    with read_connection(root, user) as source, usage.projections(source) as db:
        events, _ = _event_sources(db, root, user)
        if not db.in_transaction:
            db.execute("BEGIN")
        if execution_id:
            usage_rows = db.execute(
                f"SELECT * FROM {events} WHERE execution_id=? ORDER BY occurred_at ASC,event_id ASC",
                (execution_id,),
            ).fetchall()
        else:
            usage_rows = db.execute(
                f"SELECT * FROM {events} WHERE call_key=? ORDER BY occurred_at ASC,event_id ASC",
                (call_key,),
            ).fetchall()
            if usage_rows and usage_rows[0]["execution_id"]:
                execution_id = usage_rows[0]["execution_id"]
        execution_row = None
        if execution_id and source is not None:
            execution_row = source.execute(
                "SELECT t.*,coalesce(json_extract(i.record_json,'$.root_execution_id'),'') AS integration_root "
                "FROM card_tool_executions t JOIN card_integrations i USING(integration_id) "
                "WHERE t.execution_id=?",
                (execution_id,),
            ).fetchone()
            if execution_row is None and usage_rows and usage_rows[0]["task_id"]:
                task_id = usage_rows[0]["task_id"]
                if storage_paths.SUBAGENT_ID.fullmatch(task_id):
                    sub_path = user_dir(user, root) / storage_paths.PRIVATE_STORES / task_id / "cards.sqlite3"
                    with read_connection(root, user, store_path=sub_path) as sub_db:
                        if sub_db is not None:
                            execution_row = sub_db.execute(
                                "SELECT * FROM card_tool_executions WHERE execution_id=?",
                                (execution_id,),
                            ).fetchone()
        link_status = classify_tool_link(execution_row, usage_rows)
        totals = dict.fromkeys(usage.COUNTERS, 0)
        for row in usage_rows:
            for field in usage.COUNTERS:
                totals[field] += row[field]
        execution = dict(execution_row) if execution_row is not None else None
        if execution is not None:
            original = json.loads(execution["original_call"])
            execution["tool_name"] = original.get("name", "")
            if execution.get("started_at") and execution.get("finished_at"):
                start = datetime.fromisoformat(execution["started_at"].replace("Z", "+00:00"))
                end = datetime.fromisoformat(execution["finished_at"].replace("Z", "+00:00"))
                execution["duration_ms"] = round((end - start).total_seconds() * 1000.0, 1)
            else:
                execution["duration_ms"] = None
        return {
            "link_status": link_status,
            "execution": execution,
            "usage_events": [dict(row) for row in usage_rows],
            "direct_usage": _metrics(totals),
        }
