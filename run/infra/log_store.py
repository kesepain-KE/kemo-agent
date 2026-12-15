"""SQLite-backed structured runtime logs."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator
from zoneinfo import ZoneInfo
import yaml

from run.infra.runtime_diagnostics import diagnostic_identifier, invalidate_runtime_log_cache
from run.infra.message_log_projection import message_log_exchanges
from run.infra.sqlite_migrations import add_missing_columns, enable_wal, execute_schema, schema_migration
from run.infra.log_retention import DEFAULT_RETENTION_DAYS as DEFAULT_RETENTION_DAYS
from run.infra.log_retention import log_retention_from_config


BEIJING = ZoneInfo("Asia/Shanghai")
LOG_DB_RELATIVE = Path("runtime") / "logs.sqlite3"
LOG_DB_SCHEMA_VERSION = 3
_CRON_ATTEMPT_LOG_FIELDS = (
    "occurrence_id", "attempt_id", "run_attempt", "retry_attempts", "retry_at", "next_retry_at",
    "failure_category", "failure_code", "retry_trigger", "attempt_status",
)
_STORE_LOCKS: dict[str, threading.RLock] = {}
_STORE_LOCKS_GUARD = threading.Lock()
_READY_PATHS: set[str] = set()


class LogStoreError(RuntimeError):
    """Structured log persistence failed."""


def _store_lock(path: Path) -> threading.RLock:
    key = str(path.resolve()).casefold()
    with _STORE_LOCKS_GUARD:
        return _STORE_LOCKS.setdefault(key, threading.RLock())


def _compact_text(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _json_object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _epoch_ms(value: Any) -> int:
    raw = str(value or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        parsed = datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BEIJING)
    return int(parsed.timestamp() * 1000)


def _fingerprint(*values: Any) -> str:
    payload = "\x1f".join(str(value or "") for value in values)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class LogStore:
    """Cross-platform SQLite store for structured runtime events."""

    def __init__(self, root: Path, *, retention_days: int | None = None) -> None:
        self.root = root.resolve()
        self.path = self.root / LOG_DB_RELATIVE
        self._lock = _store_lock(self.path)
        self._retention_override = retention_days

    @property
    def retention_days(self) -> int:
        return self._configured_retention(self._retention_override)

    def _configured_retention(self, value: int | None) -> int:
        if value is not None:
            return max(0, int(value))
        raw = os.environ.get("KEMO_LOG_RETENTION_DAYS")
        try:
            if raw is not None:
                return max(0, int(raw))
        except (TypeError, ValueError):
            pass
        try:
            document = yaml.safe_load(
                (self.root / "config/global_config.yaml").read_text("utf-8")
            )
        except (OSError, ValueError, yaml.YAMLError):
            document = None
        return log_retention_from_config(document)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            database_existed = self.path.is_file()
            connection = sqlite3.connect(self.path, timeout=5.0)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout=5000")
            with self._lock:
                ready_key = str(self.path.resolve()).casefold()
                if not database_existed:
                    _READY_PATHS.discard(ready_key)
                if ready_key not in _READY_PATHS:
                    with schema_migration(
                        connection, target=LOG_DB_SCHEMA_VERSION, meta_table=None,
                        required={
                            "log_meta": (), "task_hub_cleaned_records": (),
                            "cron_execution_logs": (), "message_route_logs": ("exchange_id",),
                            "message_route_state": ("input_status", "input_restart_count",
                                                    "input_last_restart_at", "input_error"),
                        },
                    ):
                        execute_schema(connection,
                            """
                            CREATE TABLE IF NOT EXISTS log_meta (
                                key TEXT PRIMARY KEY,
                                value TEXT NOT NULL
                            );
                            CREATE TABLE IF NOT EXISTS task_hub_cleaned_records (
                                user TEXT NOT NULL,
                                kind TEXT NOT NULL,
                                record_id TEXT NOT NULL,
                                updated_at TEXT NOT NULL,
                                PRIMARY KEY(user, kind, record_id, updated_at)
                            );
                            CREATE TABLE IF NOT EXISTS cron_execution_logs (
                                id INTEGER PRIMARY KEY AUTOINCREMENT,
                                event_key TEXT NOT NULL UNIQUE,
                                occurred_at TEXT NOT NULL,
                                occurred_at_ms INTEGER NOT NULL,
                                user TEXT NOT NULL,
                                task_id TEXT NOT NULL,
                                status TEXT NOT NULL,
                                duration_ms INTEGER NOT NULL DEFAULT 0,
                                result_json TEXT NOT NULL DEFAULT '{}',
                                error_json TEXT,
                                created_at_ms INTEGER NOT NULL
                            );
                            CREATE INDEX IF NOT EXISTS idx_cron_user_time
                                ON cron_execution_logs(user, occurred_at_ms DESC, id DESC);
                            CREATE INDEX IF NOT EXISTS idx_cron_task_time
                                ON cron_execution_logs(task_id, occurred_at_ms DESC, id DESC);
                            CREATE INDEX IF NOT EXISTS idx_cron_user_task_time
                                ON cron_execution_logs(user, task_id, occurred_at_ms DESC, id DESC);
                            CREATE TABLE IF NOT EXISTS message_route_logs (
                                id INTEGER PRIMARY KEY AUTOINCREMENT,
                                event_key TEXT NOT NULL UNIQUE,
                                occurred_at TEXT NOT NULL,
                                occurred_at_ms INTEGER NOT NULL,
                                user TEXT NOT NULL,
                                machine_id TEXT NOT NULL,
                                platform TEXT NOT NULL,
                                chat_type TEXT NOT NULL,
                                chat_id TEXT NOT NULL,
                                direction TEXT NOT NULL,
                                kind TEXT NOT NULL,
                                content TEXT NOT NULL DEFAULT '',
                                file_path TEXT,
                                mime TEXT,
                                size INTEGER,
                                success INTEGER NOT NULL DEFAULT 1,
                                source TEXT NOT NULL,
                                created_at_ms INTEGER NOT NULL
                            );
                            CREATE INDEX IF NOT EXISTS idx_message_machine_time
                                ON message_route_logs(machine_id, occurred_at_ms DESC, id DESC);
                            CREATE INDEX IF NOT EXISTS idx_message_user_time
                                ON message_route_logs(user, occurred_at_ms DESC, id DESC);
                            CREATE TABLE IF NOT EXISTS message_route_state (
                                machine_id TEXT PRIMARY KEY,
                                user TEXT NOT NULL,
                                platform TEXT NOT NULL,
                                schema_version INTEGER NOT NULL,
                                health TEXT NOT NULL,
                                last_check TEXT,
                                last_message_at TEXT,
                                error TEXT,
                                latency_ms INTEGER,
                                messages_received_today INTEGER NOT NULL DEFAULT 0,
                                messages_sent_today INTEGER NOT NULL DEFAULT 0,
                                input_status TEXT NOT NULL,
                                input_restart_count INTEGER NOT NULL DEFAULT 0,
                                input_last_restart_at TEXT,
                                input_error TEXT,
                                extra_json TEXT NOT NULL DEFAULT '{}',
                                updated_at TEXT NOT NULL
                            );
                            CREATE INDEX IF NOT EXISTS idx_message_route_state_user
                                ON message_route_state(user, platform);
                            """
                        )
                        add_missing_columns(connection, "message_route_logs", {
                            "exchange_id": "TEXT NOT NULL DEFAULT ''",
                        })
                        add_missing_columns(connection, "message_route_state", {
                            "input_status": "TEXT NOT NULL DEFAULT 'unknown'",
                            "input_restart_count": "INTEGER NOT NULL DEFAULT 0",
                            "input_last_restart_at": "TEXT",
                            "input_error": "TEXT",
                        })
                    enable_wal(connection)
                    try:
                        self.path.parent.chmod(0o700)
                        self.path.chmod(0o600)
                    except OSError as error:
                        logging.getLogger(__name__).warning("Log storage permissions unchanged (%s)", type(error).__name__)
                    _READY_PATHS.add(ready_key)
                yield connection
                connection.commit()
        except (OSError, sqlite3.Error) as exc:
            raise LogStoreError(f"日志数据库不可用：{exc}") from exc
        finally:
            if connection is not None:
                connection.close()

    def _prune(self, connection: sqlite3.Connection) -> int:
        retention_days = self.retention_days
        if retention_days <= 0:
            return 0
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        last = connection.execute(
            "SELECT value FROM log_meta WHERE key = 'last_pruned_ms'"
        ).fetchone()
        last_policy = connection.execute(
            "SELECT value FROM log_meta WHERE key = 'last_pruned_retention_days'"
        ).fetchone()
        if (last is not None and last_policy is not None
                and last_policy[0] == str(retention_days) and now_ms - int(last[0] or 0) < 86_400_000):
            return 0
        cutoff = int((datetime.now(timezone.utc) - timedelta(days=retention_days)).timestamp() * 1000)
        before = connection.total_changes
        for table in ("cron_execution_logs", "message_route_logs"):
            connection.execute(f"DELETE FROM {table} WHERE rowid IN "
                               f"(SELECT rowid FROM {table} WHERE occurred_at_ms < ? LIMIT 1000)",
                               (cutoff,))
        deleted = connection.total_changes - before
        remaining = any(connection.execute(
            f"SELECT 1 FROM {table} WHERE occurred_at_ms < ? LIMIT 1", (cutoff,)
        ).fetchone() is not None for table in ("cron_execution_logs", "message_route_logs"))
        if remaining:
            return max(0, deleted)  # Next append continues another bounded batch.
        connection.execute(
            "INSERT INTO log_meta(key, value) VALUES('last_pruned_ms', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(now_ms),),
        )
        connection.execute(
            "INSERT INTO log_meta(key, value) VALUES('last_pruned_retention_days', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(retention_days),),
        )
        return max(0, deleted)

    def _compact_if_needed(self) -> None:
        """Reclaim substantial free space after retention pruning, at most weekly."""

        try:
            if not self.path.is_file() or self.path.stat().st_size < 64 * 1024 * 1024:
                return
            with self._lock:
                connection = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
                try:
                    connection.execute("PRAGMA busy_timeout=5000")
                    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
                    row = connection.execute(
                        "SELECT value FROM log_meta WHERE key = 'last_compacted_ms'"
                    ).fetchone()
                    if row is not None and now_ms - int(row[0] or 0) < 7 * 86_400_000:
                        return
                    page_count = int(connection.execute("PRAGMA page_count").fetchone()[0] or 0)
                    free_pages = int(connection.execute("PRAGMA freelist_count").fetchone()[0] or 0)
                    if page_count <= 0 or free_pages / page_count < 0.25:
                        return
                    connection.execute("VACUUM")
                    connection.execute(
                        "INSERT INTO log_meta(key, value) VALUES('last_compacted_ms', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (str(now_ms),),
                    )
                finally:
                    connection.close()
        except (OSError, sqlite3.Error, ValueError):
            return

    def append_cron(self, record: dict[str, Any]) -> None:
        self.append_cron_records([record])

    def append_cron_records(self, records: list[dict[str, Any]]) -> None:
        if not records:
            return
        pruned = 0
        with self._connection() as connection:
            for record in records:
                occurred_at = str(record.get("executed_at") or datetime.now(BEIJING).isoformat())
                user = str(record.get("user") or "")
                task_id = str(record.get("task_id") or "")
                status = str(record.get("status") or "unknown")
                result = dict(_json_object(record.get("result")))
                if "occurrence_id" in record:
                    result["cron_attempt"] = {field: record[field] for field in _CRON_ATTEMPT_LOG_FIELDS if field in record}
                error = record.get("error") if isinstance(record.get("error"), dict) else None
                event_key = _fingerprint(
                    "cron", user, task_id, occurred_at, status,
                    record.get("duration_ms"), _json_text(result),
                    _json_text(error) if error is not None else "",
                )
                connection.execute(
                    """INSERT OR IGNORE INTO cron_execution_logs
                    (event_key, occurred_at, occurred_at_ms, user, task_id, status,
                     duration_ms, result_json, error_json, created_at_ms)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        event_key, occurred_at, _epoch_ms(occurred_at), user, task_id,
                        status, max(0, int(record.get("duration_ms") or 0)),
                        _json_text(result), _json_text(error) if error is not None else None,
                        int(datetime.now(timezone.utc).timestamp() * 1000),
                    ),
                )
            pruned = self._prune(connection)
        if pruned:
            self._compact_if_needed()
        invalidate_runtime_log_cache(self.root)

    @staticmethod
    def _decode_cron_rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        result = []
        for row in rows:
            detail = _json_object(json.loads(row["result_json"] or "{}"))
            attempt = _json_object(detail.pop("cron_attempt", None))
            result.append({
                "id": f"{row['task_id']}:{row['event_key']}",
                "user": row["user"], "task_id": row["task_id"],
                "executed_at": row["occurred_at"],
                "status": row["status"], "duration_ms": int(row["duration_ms"] or 0),
                "result": detail,
                "error": json.loads(row["error_json"]) if row["error_json"] else None,
                "source": "execution_log",
                **{field: attempt[field] for field in _CRON_ATTEMPT_LOG_FIELDS if field in attempt},
            })
        return result

    def list_cron(
        self,
        user: str,
        *,
        limit: int = 1000,
        exclude_task_ids: set[str] | frozenset[str] | None = None,
        task_hub_visible_only: bool = False,
    ) -> list[dict[str, Any]]:
        excluded = sorted({str(task_id) for task_id in (exclude_task_ids or ()) if str(task_id)})
        exclusion_sql = ""
        parameters: list[Any] = [user]
        if excluded:
            exclusion_sql = f" AND task_id NOT IN ({','.join('?' for _ in excluded)})"
            parameters.extend(excluded)
        if task_hub_visible_only:
            exclusion_sql += """ AND NOT EXISTS (
                SELECT 1 FROM task_hub_cleaned_records h
                WHERE h.user=cron_execution_logs.user AND h.kind='cron'
                  AND h.record_id=cron_execution_logs.task_id || ':' || cron_execution_logs.event_key
                  AND h.updated_at=cron_execution_logs.occurred_at)"""
        parameters.append(max(1, min(5000, int(limit))))
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT event_key, occurred_at, user, task_id, status, duration_ms,
                          result_json, error_json
                   FROM cron_execution_logs WHERE user = ?"""
                + exclusion_sql
                + " ORDER BY occurred_at_ms DESC, id DESC LIMIT ?",
                parameters,
            ).fetchall()
        return self._decode_cron_rows(rows)

    def list_cron_for_task(
        self,
        user: str,
        task_id: str,
        *,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT event_key, occurred_at, user, task_id, status, duration_ms,
                          result_json, error_json
                   FROM cron_execution_logs WHERE user = ? AND task_id = ?
                   ORDER BY occurred_at_ms DESC, id DESC LIMIT ?""",
                (user, task_id, max(1, min(5000, int(limit)))),
            ).fetchall()
        return self._decode_cron_rows(rows)

    def runtime_log_records(self, user: str) -> list[dict[str, Any]]:
        """Bounded owner-scoped projection with redacted message bodies."""
        with self._connection() as connection:
            # Seek each owner separately so a large history never needs sorting
            # in full for the IN(user, system) merge.
            cron = []
            for owner in dict.fromkeys((user, "__system__")):
                cron.extend(connection.execute(
                    """SELECT event_key, occurred_at, task_id, status, duration_ms, occurred_at_ms, id
                       FROM cron_execution_logs WHERE user=?
                       ORDER BY occurred_at_ms DESC, id DESC LIMIT 200""", (owner,),
                ).fetchall())
            cron = sorted(cron, key=lambda row: (row["occurred_at_ms"], row["id"]), reverse=True)[:200]
            messages = connection.execute(
                """SELECT id, event_key, occurred_at, occurred_at_ms, user, machine_id,
                          platform, chat_type, chat_id, exchange_id, direction, kind, success, content,
                          mime, size
                   FROM message_route_logs WHERE user=?
                   ORDER BY occurred_at_ms DESC, id DESC LIMIT 200""", (user,),
            ).fetchall()
        return [
            {"id": "cron:" + row["event_key"], "category": "backend",
             "title": diagnostic_identifier(row["task_id"]), "occurred_at": row["occurred_at"],
             "status": diagnostic_identifier(row["status"]), "duration_ms": row["duration_ms"],
             "detail": "系统/定时任务执行记录（高频成功记录可能已聚合）", "source": "sqlite"}
            for row in cron
        ] + message_log_exchanges(messages)

    def append_message_entries(self, entries: list[dict[str, Any]]) -> None:
        if not entries:
            return
        pruned = 0
        with self._connection() as connection:
            for entry in entries:
                event_key = _fingerprint(
                    "message", entry.get("machine_id"), entry.get("user"),
                    entry.get("occurred_at"), entry.get("chat_type"),
                    entry.get("chat_id"), entry.get("direction"), entry.get("kind"),
                    _compact_text(entry.get("content")), entry.get("file_path"), entry.get("mime"),
                    entry.get("size"), entry.get("success"),
                    *([entry["exchange_id"]] if entry.get("exchange_id") else []),
                )
                connection.execute(
                    """INSERT OR IGNORE INTO message_route_logs
                    (event_key, occurred_at, occurred_at_ms, user, machine_id, platform,
                     chat_type, chat_id, direction, kind, content, file_path, mime,
                     size, success, source, created_at_ms, exchange_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        event_key, str(entry.get("occurred_at") or ""),
                        _epoch_ms(entry.get("occurred_at")), str(entry.get("user") or ""),
                        str(entry.get("machine_id") or ""), str(entry.get("platform") or ""),
                        str(entry.get("chat_type") or ""), str(entry.get("chat_id") or ""),
                        str(entry.get("direction") or ""), str(entry.get("kind") or ""),
                        str(entry.get("content") or ""), entry.get("file_path"),
                        entry.get("mime"), entry.get("size"),
                        1 if entry.get("success", True) else 0,
                        str(entry.get("source") or "runtime/logs.sqlite3"),
                        int(datetime.now(timezone.utc).timestamp() * 1000),
                        str(entry.get("exchange_id") or ""),
                    ),
                )
            pruned = self._prune(connection)
        if pruned:
            self._compact_if_needed()
        invalidate_runtime_log_cache(self.root)

    def list_messages(self, machine_id: str, *, limit: int = 500, user: str | None = None) -> list[dict[str, Any]]:
        owner_clause = " AND user = ?" if user is not None else ""
        parameters = (machine_id, user) if user is not None else (machine_id,)
        with self._connection() as connection:
            rows = connection.execute(
                f"""SELECT event_key, occurred_at, chat_type, chat_id, exchange_id, direction, kind,
                          content, file_path, mime, size, success, source
                   FROM message_route_logs WHERE machine_id = ?{owner_clause}
                   ORDER BY occurred_at_ms DESC, id DESC LIMIT ?""",
                (*parameters, max(1, min(5000, int(limit)))),
            ).fetchall()
        return [
            {
                "timestamp": row["occurred_at"], "chat_type": row["chat_type"],
                "chat_id": row["chat_id"], "source": row["source"],
                "exchange_id": row["exchange_id"],
                "id": f"{machine_id}:{row['event_key']}",
                "direction": row["direction"], "kind": row["kind"],
                "content": row["content"],
                "file_path": row["file_path"], "success": bool(row["success"]),
                **({"mime": row["mime"]} if row["mime"] else {}),
                **({"size": int(row["size"])} if row["size"] is not None else {}),
            }
            for row in rows
        ]

    def count_messages(self, machine_id: str, *, date_prefix: str | None = None, user: str | None = None) -> int:
        query = "SELECT COUNT(*) FROM message_route_logs WHERE machine_id = ?"
        parameters: tuple[Any, ...] = (machine_id,)
        if user is not None:
            query += " AND user = ?"
            parameters += (user,)
        if date_prefix:
            query += " AND occurred_at LIKE ?"
            parameters += (f"{date_prefix}%",)
        with self._connection() as connection:
            row = connection.execute(query, parameters).fetchone()
        return max(0, int(row[0] if row is not None else 0))

    def delete_message_logs(self, machine_id: str, *, user: str) -> int:
        with self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM message_route_logs WHERE machine_id = ? AND user = ?",
                (machine_id, user),
            )
        invalidate_runtime_log_cache(self.root)
        return max(0, int(cursor.rowcount or 0))

    def delete_message_route_state(self, machine_id: str, *, user: str) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                "DELETE FROM message_route_state WHERE machine_id=? AND user=?",
                (machine_id, user),
            )
        return cursor.rowcount > 0

    def read_message_route_state(self, machine_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM message_route_state WHERE machine_id=?",
                (machine_id,),
            ).fetchone()
        if row is None:
            return None
        extra = _json_object(json.loads(row["extra_json"] or "{}"))
        return {
            **extra,
            "schema_version": int(row["schema_version"]),
            "health": str(row["health"]),
            "last_check": row["last_check"],
            "last_message_at": row["last_message_at"],
            "error": row["error"],
            "latency_ms": int(row["latency_ms"]) if row["latency_ms"] is not None else None,
            "messages_received_today": int(row["messages_received_today"] or 0),
            "messages_sent_today": int(row["messages_sent_today"] or 0),
            "input_status": str(row["input_status"]),
            "input_restart_count": int(row["input_restart_count"] or 0),
            "input_last_restart_at": row["input_last_restart_at"],
            "input_error": row["input_error"],
        }

    def write_message_route_state(
        self,
        machine_id: str,
        *,
        user: str,
        platform: str,
        state: dict[str, Any],
    ) -> None:
        standard = {
            "schema_version", "health", "last_check", "last_message_at",
            "error", "latency_ms", "messages_received_today",
            "messages_sent_today", "input_status", "input_restart_count",
            "input_last_restart_at", "input_error",
        }
        extra = {key: value for key, value in state.items() if key not in standard}
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO message_route_state(
                    machine_id, user, platform, schema_version, health,
                    last_check, last_message_at, error, latency_ms,
                    messages_received_today, messages_sent_today, input_status,
                    input_restart_count, input_last_restart_at, input_error,
                    extra_json, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(machine_id) DO UPDATE SET
                    user=excluded.user,
                    platform=excluded.platform,
                    schema_version=excluded.schema_version,
                    health=excluded.health,
                    last_check=excluded.last_check,
                    last_message_at=excluded.last_message_at,
                    error=excluded.error,
                    latency_ms=excluded.latency_ms,
                    messages_received_today=excluded.messages_received_today,
                    messages_sent_today=excluded.messages_sent_today,
                    input_status=excluded.input_status,
                    input_restart_count=excluded.input_restart_count,
                    input_last_restart_at=excluded.input_last_restart_at,
                    input_error=excluded.input_error,
                    extra_json=excluded.extra_json,
                    updated_at=excluded.updated_at
                """,
                (
                    machine_id, user, platform,
                    max(1, int(state.get("schema_version") or 1)),
                    str(state.get("health") or "unknown"), state.get("last_check"),
                    state.get("last_message_at"),
                    None if state.get("error") is None else str(state.get("error")),
                    state.get("latency_ms"),
                    max(0, int(state.get("messages_received_today") or 0)),
                    max(0, int(state.get("messages_sent_today") or 0)),
                    str(state.get("input_status") or "unknown"),
                    max(0, int(state.get("input_restart_count") or 0)),
                    state.get("input_last_restart_at"),
                    None if state.get("input_error") is None else str(state.get("input_error")),
                    _json_text(extra), datetime.now(timezone.utc).isoformat(),
                ),
            )
