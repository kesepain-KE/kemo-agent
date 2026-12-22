"""Beijing calendar windows over the user's numeric ledger, independent of chat lifetime."""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json

from run.cards import usage
from run.cards.schema import read_connection

DIMENSIONS = {"session": "session_key", "turn": "integration_id", "agent": "agent",
              "task": "task_id", "tool": "tool", "call": "call_key",
              "model": "model", "purpose": "purpose", "request": "event_id"}
PERIODS = {"today": 1, "7d": 7, "30d": 30, "year": 365, "all": 0}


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


def _sessions(db, totals, events, limit, offset):
    # Session projections already include every direct and delegated request.
    # The remainder is the anonymous/background bucket. Only look up timestamps
    # for this page, never regroup all retained events for an unfiltered ranking.
    active = db.execute(f"SELECT {usage.SUMS} FROM usage_totals WHERE axis='session'").fetchone()
    other = tuple(totals[k] - (active[k] or 0) for k in usage.COUNTERS)
    sql = (f"SELECT bucket AS id,{_COLUMNS} FROM usage_totals WHERE axis='session' "
           "AND (request_count OR tool_count OR estimated_count OR total_tokens)")
    if any(other):
        sql += " UNION ALL SELECT ''," + ",".join("?" for _ in other)
    rows = db.execute(f"{sql} ORDER BY {_RANK} LIMIT ? OFFSET ?", (*(other if any(other) else ()), limit, offset))
    result = []
    for row in rows:
        when = db.execute(f"SELECT max(occurred_at) FROM {events} WHERE session_key=?", (row["id"],)).fetchone()[0]
        result.append({**dict(row), "last_seen": when})
    return result


def _grouped(db, dimension, totals, end, where, params, page, page_size, events):
    column = DIMENSIONS[dimension]
    limit, offset = page_size + 1, (page - 1) * page_size
    if dimension == "session" and not where and not db.execute(
        f"SELECT 1 FROM {events} WHERE occurred_at<? OR occurred_at>=? LIMIT 1", (totals["start"], end)
    ).fetchone():
        return _sessions(db, totals, events, limit, offset)
    if dimension in ("agent", "task", "tool", "call", "model"):
        where += f" AND {column}!=''"
    args = (totals["start"], end, *params, limit, offset)
    if dimension == "request":
        # Each request already has one unique receipt. Avoid a GROUP BY and a
        # sort of the entire ledger to show a single chronological page.
        return db.execute(
            f"SELECT event_id AS id,occurred_at AS last_seen,{_COLUMNS},session_key,integration_id,"
            f"task_id,call_key,agent,tool,model,purpose,state,kind FROM {events} "
            f"WHERE occurred_at>=? AND occurred_at<? AND kind!='tool'{where} "
            "ORDER BY occurred_at DESC,event_id LIMIT ? OFFSET ?", args,
        ).fetchall()
    extra = {"task": ",max(agent) AS agent", "call": ",max(tool) AS tool"}.get(dimension, "")
    order = "last_seen DESC,id" if dimension in ("call", "turn") else _RANK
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


def report(root, user, *, now=None, period="today", dimension="", page=1, page_size=15, filters=None):
    today = (now or datetime.now(usage.BEIJING)).astimezone(usage.BEIJING).date()
    filters = filters or {}
    params, where = [], ""
    for axis, value in filters.items():
        if value is not None:
            where += f" AND {DIMENSIONS[axis]}=?"
            params.append(value)
    with read_connection(root, user) as source, usage.projections(source) as db:
        events, totals_table = "usage_events", "usage_totals"
        if usage.attach_background(db, root, user):
            events = "(SELECT * FROM main.usage_events UNION ALL SELECT * FROM jobs.usage_events)"
            totals_table = "(SELECT * FROM main.usage_totals UNION ALL SELECT * FROM jobs.usage_totals)"
        if not db.in_transaction:
            db.execute("BEGIN")
        totals = _series(db, today, period, where, params, events, totals_table)
        if not dimension:
            return totals
        end = (today + timedelta(days=1)).isoformat()
        entries = _grouped(db, dimension, totals, end, where, params, page, page_size, events)
        rows = list(_entries(source, entries[:page_size], dimension))
        more = len(entries) > page_size
        return {"tokens": totals, "dimension": dimension, "period": period,
                "page": page, "page_size": page_size, "more": more, "rows": rows}
