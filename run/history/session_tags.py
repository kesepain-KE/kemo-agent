"""User-local tag metadata for visible CardStream histories."""
from __future__ import annotations

from datetime import datetime, timezone
from unicodedata import category

from run.cards import CardConflictError, CardStore
from run.history.archive_query_common import VISIBLE


class HistoryTagNotFound(LookupError):
    pass


class TaggableArchiveNotFound(LookupError):
    pass


class InvalidHistoryTagName(ValueError):
    pass


_TAG_SUMMARY = f"""
    SELECT t.id,t.name,(
        SELECT count(*) FROM history_tag_archives a
        JOIN card_sessions s ON (s.source,s.session_id,s.generation)=(a.source,a.session_id,a.generation)
        WHERE a.tag_id=t.id AND {VISIBLE}
    ) AS archive_count
    FROM history_tags t
"""


def _tag_name(name):
    if any(category(char) in {"Cc", "Cs", "Zl", "Zp"} for char in name):
        raise InvalidHistoryTagName("标签名称不能包含换行或控制字符")
    name = " ".join(name.split())
    if not 1 <= len(name) <= 40:
        raise InvalidHistoryTagName("标签名称须为 1 至 40 个字符")
    return name, name.casefold()


def require_tag_name(db, tag_id):
    row = db.execute("SELECT name FROM history_tags WHERE id=?", (tag_id,)).fetchone() if db else None
    if row is None:
        raise HistoryTagNotFound("标签不存在或已删除")
    return row["name"]


def list_history_tags(root, user, *, query="", limit=100, offset=0):
    store = CardStore(root, user)
    if not store.path.is_file():
        return {"user": user, "tags": [], "total": 0, "offset": offset, "next_offset": None, "has_more": False}
    key = " ".join(query.split()).casefold()
    where, args = (" WHERE instr(t.name_key,?)>0", (key,)) if key else ("", ())
    with store.db() as db:
        total = db.execute("SELECT count(*) FROM history_tags t" + where, args).fetchone()[0]
        tags = [dict(row) for row in db.execute(
            _TAG_SUMMARY + where + " ORDER BY t.name_key,t.id LIMIT ? OFFSET ?", (*args, limit, offset),
        )]
    end = offset + len(tags)
    return {"user": user, "tags": tags, "total": total, "offset": offset,
            "next_offset": end if end < total else None, "has_more": end < total}


def create_history_tag(root, user, name):
    name, key = _tag_name(name)
    now = datetime.now(timezone.utc).isoformat()
    with CardStore(root, user).db(write=True) as db:
        db.execute("INSERT INTO history_tags(name,name_key,created_at,updated_at) VALUES(?,?,?,?) "
                   "ON CONFLICT(name_key) DO NOTHING", (name, key, now, now))
        return dict(db.execute(_TAG_SUMMARY + " WHERE t.name_key=?", (key,)).fetchone())


def rename_history_tag(root, user, tag_id, name):
    name, key = _tag_name(name)
    store = CardStore(root, user)
    if not store.path.is_file():
        require_tag_name(None, tag_id)
    with store.db(write=True) as db:
        require_tag_name(db, tag_id)
        if db.execute("SELECT 1 FROM history_tags WHERE name_key=? AND id!=?", (key, tag_id)).fetchone():
            raise CardConflictError("已有同名标签")
        db.execute("UPDATE history_tags SET name=?,name_key=?,updated_at=? WHERE id=?",
                   (name, key, datetime.now(timezone.utc).isoformat(), tag_id))
        return dict(db.execute(_TAG_SUMMARY + " WHERE t.id=?", (tag_id,)).fetchone())


def delete_history_tag(root, user, tag_id):
    store = CardStore(root, user)
    if not store.path.is_file():
        require_tag_name(None, tag_id)
    with store.db(write=True) as db:
        require_tag_name(db, tag_id)
        removed = db.execute("SELECT count(*) FROM history_tag_archives WHERE tag_id=?", (tag_id,)).fetchone()[0]
        db.execute("DELETE FROM history_tags WHERE id=?", (tag_id,))
        return removed


def _archive_generation(db, source, session_id):
    row = db.execute(f"SELECT s.generation FROM card_sessions s WHERE s.source=? AND s.session_id=? AND {VISIBLE}",
                     (source, session_id)).fetchone() if db else None
    if row is None:
        raise TaggableArchiveNotFound("历史对话不存在、不可见或还没有内容")
    return row["generation"]


def _archive_tags(db, user, identity):
    tags = [dict(row) for row in db.execute(
        "SELECT t.id,t.name FROM history_tags t JOIN history_tag_archives a ON a.tag_id=t.id "
        "WHERE (a.source,a.session_id,a.generation)=(?,?,?) ORDER BY t.name_key,t.id", identity,
    )]
    return {"user": user, "source": identity[0], "session_id": identity[1], "generation": identity[2], "tags": tags}


def get_session_tags(root, user, source, session_id):
    store = CardStore(root, user)
    if not store.path.is_file():
        _archive_generation(None, source, session_id)
    with store.db() as db:
        return _archive_tags(db, user, (source, session_id, _archive_generation(db, source, session_id)))


def set_session_tag(root, user, source, session_id, generation, tag_id, selected):
    store = CardStore(root, user)
    if not store.path.is_file():
        require_tag_name(None, tag_id)
    with store.db(write=True) as db:
        require_tag_name(db, tag_id)
        if _archive_generation(db, source, session_id) != generation:
            raise CardConflictError("归档代际已改变，请重新打开标签面板")
        identity = source, session_id, generation
        if selected:
            db.execute("INSERT INTO history_tag_archives(tag_id,source,session_id,generation,created_at) "
                       "VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING",
                       (tag_id, *identity, datetime.now(timezone.utc).isoformat()))
        else:
            db.execute("DELETE FROM history_tag_archives WHERE (tag_id,source,session_id,generation)=(?,?,?,?)",
                       (tag_id, *identity))
        return {**_archive_tags(db, user, identity), "selected": selected}


def unlink_session_tags(db, key):
    db.execute("DELETE FROM history_tag_archives WHERE (source,session_id,generation)="
               "(SELECT source,session_id,generation FROM card_sessions WHERE session_key=?)", (key,))
