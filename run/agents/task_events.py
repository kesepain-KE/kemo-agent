"""Bounded public events. The task head and event suffix share one transaction."""
from __future__ import annotations

import json

from run.infra import SchemaMigrationError, schema_migration


VERSION = 2
_LIMIT = 160
_COLUMNS = ("id", "parent", "source", "session", "updated", "record")


def initialize(db):
    with schema_migration(db, target=VERSION, meta_table=None, required={
        "agent_tasks": _COLUMNS, "agent_task_events": ("task_id", "seq", "event"),
    }) as version:
        if version == VERSION:
            return  # Another process finished the migration while we waited.
        db.execute("""CREATE TABLE IF NOT EXISTS agent_tasks(
            id TEXT PRIMARY KEY, parent TEXT NOT NULL, source TEXT NOT NULL,
            session TEXT NOT NULL, updated TEXT NOT NULL, record TEXT NOT NULL)""")
        actual = {row[1] for row in db.execute("PRAGMA table_info(agent_tasks)")}
        if not actual.issuperset(_COLUMNS):
            raise SchemaMigrationError("任务账本缺少必要字段，无法升级")
        db.execute("CREATE INDEX IF NOT EXISTS agent_tasks_scope ON agent_tasks(source,session,updated)")
        db.execute("CREATE INDEX IF NOT EXISTS agent_tasks_parent ON agent_tasks(parent)")
        db.execute("""CREATE TABLE agent_task_events(
            task_id TEXT NOT NULL REFERENCES agent_tasks(id) ON DELETE CASCADE,
            seq INTEGER NOT NULL CHECK(seq>0), event TEXT NOT NULL CHECK(json_valid(event)),
            PRIMARY KEY(task_id,seq))""")


def append_event(db, record, entry):
    # v1 events stay readable in place. Move only a task that actually resumes.
    seq = record.get("_event_seq", 0)
    previous = record.pop("events", [])[-(_LIMIT - 1):] if not seq else []
    task_id = record["id"]
    for event in (*previous, entry):
        seq += 1
        db.execute("INSERT INTO agent_task_events(task_id,seq,event) VALUES(?,?,?)",
                   (task_id, seq, json.dumps(event, ensure_ascii=False, separators=(",", ":"))))
    if seq > _LIMIT:
        removed = db.execute("DELETE FROM agent_task_events WHERE task_id=? AND seq=?",
                             (task_id, seq - _LIMIT))
        if removed.rowcount != 1:
            raise SchemaMigrationError("智能体任务事件水位不一致")
    record["_event_seq"] = seq
    record["_last_event_at"] = entry["at"]


def load_events(db, record):
    seq = record.get("_event_seq")
    if seq is None:
        return
    start = max(1, seq - _LIMIT + 1)
    events = []
    for row in db.execute("SELECT seq,event FROM agent_task_events WHERE task_id=? ORDER BY seq LIMIT ?",
                          (record["id"], _LIMIT + 1)):
        if row[0] != start + len(events):
            raise SchemaMigrationError("智能体任务事件序号不连续")
        events.append(json.loads(row[1]))
    if len(events) != seq - start + 1:
        raise SchemaMigrationError("智能体任务事件水位不一致")
    record["events"] = events
