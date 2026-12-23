"""Pin-aware session keyset pagination over CardStream metadata and RAW."""
from __future__ import annotations

import json
from pathlib import Path

from run.cards import CardStore, json_text
from run.history.archive_query_common import VISIBLE
from run.history.registry_store import session_record
from run.history.session_tags import require_tag_name

PIN = "coalesce(json_extract(s.record_json,'$.pinned_at'),'')"


class InvalidSessionCursor(ValueError):
    pass


def query_session_records(root: Path, user: str, **filters) -> tuple[list[dict], bool]:
    records, more, _ = query_session_page(root, user, **filters)
    return records, more


def query_session_page(root: Path, user: str, *, source: str | None = None,
                       query: str = "", limit: int | None = None,
                       before_updated_at: str = "", archive_date: str = "",
                       favorites_only: bool = False, pinned_only: bool = False,
                       recent_first: bool = False, tag_id: int | None = None) -> tuple[list[dict], bool, str | None]:
    store = CardStore(root, user)
    if not store.path.is_file():
        return [], False, require_tag_name(None, tag_id) if tag_id is not None else None
    clauses, args = ["s.lifecycle!='deleted'"], []
    if source is not None:
        clauses.append("s.source=?")
        args.append(source)
    if favorites_only:
        clauses.append("json_extract(s.record_json,'$.favorite')=1")
    if pinned_only:
        clauses.append(f"{PIN}!=''")
    if query.strip():
        clauses.append("(instr(lower(s.record_json),lower(?))>0 OR instr(lower(s.session_id),lower(?))>0 "
                       "OR EXISTS(SELECT 1 FROM context_cards c WHERE c.session_key=s.session_key "
                       "AND instr(lower(c.raw_payload),lower(?))>0))")
        args.extend([query.strip()] * 3)
    if archive_date:
        clauses.append("date(s.updated_at,'+8 hours')=?")
        args.append(archive_date)
    if tag_id is not None:
        clauses[0] = VISIBLE
        clauses.append("EXISTS(SELECT 1 FROM history_tag_archives a WHERE a.tag_id=? "
                       "AND (a.source,a.session_id,a.generation)=(s.source,s.session_id,s.generation))")
        args.append(tag_id)
    # 翻页与排序必须使用相同的字段；最近模式下，置顶操作不改变分页位置。
    keys = ("s.updated_at", "s.session_id", "s.source")
    if not recent_first:
        keys = (PIN, *keys)
    if before_updated_at:
        try:
            cursor = json.loads(before_updated_at)
        except ValueError:
            cursor = None
        mode = "cards-recent-v1" if recent_first else "cards-v1"
        if not (isinstance(cursor, list) and len(cursor) == len(keys) + 1 and cursor[0] == mode
                and all(isinstance(value, str) for value in cursor)):
            raise InvalidSessionCursor("Invalid CardStream session cursor")
        clauses.append(f"({','.join(keys)})<({','.join('?' for _ in keys)})")
        args.extend(cursor[1:])
    requested = None if limit is None else max(1, min(500, int(limit)))
    order = ", ".join(f"{key} DESC" for key in keys)
    sql = f"SELECT s.* FROM card_sessions s WHERE {' AND '.join(clauses)} ORDER BY {order}"
    if requested is not None:
        sql += " LIMIT ?"
        args.append(requested + 1)
    with store.db() as db:
        tag_name = require_tag_name(db, tag_id) if tag_id is not None else None
        rows = db.execute(sql, args).fetchall()
        selected = rows if requested is None else rows[:requested]
        return [session_record(db, row) for row in selected], requested is not None and len(rows) > requested, tag_name


def session_page_cursor(record: dict, *, recent_first: bool = False) -> str:
    prefix = ["cards-recent-v1"] if recent_first else ["cards-v1", str(record.get("pinned_at") or "")]
    return json_text([*prefix, record["updated_at"], record["session_id"], record["source"]])
