"""用户隔离的任务计划存储，具有原子写入和版本检查。"""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from math import ceil
from pathlib import Path
from typing import Any, Callable

from run.infra import add_missing_columns, enable_wal, execute_schema, schema_migration
from run.tasks.execution_lease import (
    ExecutionSlot, StaleExecution, ExecutionBusy, dependencies_live, owner_dead, reset_step, settle,
    finish_execution as _finish_execution, retire_drained as _retire_drained,
)
from run.tasks.errors import (
    PlanConflictError,
    PlanError,
    PlanNotFoundError,
    PlanValidationError,
)
from run.tasks.revision_codec import (
    _contains_revision_redaction,
    _externalize_revision_values,
    _json_text,
    _json_value,
    _normalized_key,  # noqa: F401 - public run.tasks compatibility export
    _redact_secret_text,
    _redact_revision_secrets,
    _restore_revision_values,
    _snapshot_text,
    _snapshot_value,
    _validate_sensitive_argument_change,
)

from run.tasks.plan_validation import (
    PLAN_ID_RE,  # noqa: F401 - public run.tasks compatibility export
    ROLLBACK_SAFE_PLAN_STATUSES,
    STEP_ID_RE,  # noqa: F401 - public run.tasks compatibility export
    SCHEMA_VERSION,  # noqa: F401 - public run.tasks compatibility export
    _now,
    _plan_dir,
    _validate_plan,
    normalize_plan,  # noqa: F401 - public run.tasks compatibility export
)

_STORE_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_STORE_LOCKS_GUARD = threading.Lock()
_READY_DATABASES: set[str] = set()
_READY_DATABASES_GUARD = threading.Lock()
TASK_PLAN_DB_FILENAME = "task_plans.sqlite3"
TASK_PLAN_DB_SCHEMA_VERSION = 2
APPROVAL_WAIT_SECONDS = 30 * 60


def _store_lock(root: Path, user: str) -> threading.RLock:
    key = (str(root.resolve()).casefold(), user)
    with _STORE_LOCKS_GUARD:
        return _STORE_LOCKS.setdefault(key, threading.RLock())


class PlanStore:
    """SQLite-authoritative plan storage with one-time JSON migration."""

    def __init__(self, root: Path, user: str) -> None:
        self.root = root.resolve()
        self.user = user
        self._dir = _plan_dir(self.root, self.user)
        self.path = self._dir / TASK_PLAN_DB_FILENAME
        self._lock = _store_lock(self.root, self.user)

    @staticmethod
    def _needs_revision_migration(database: sqlite3.Connection) -> bool:
        return database.execute(
            "SELECT 1 FROM task_plans AS p WHERE NOT EXISTS ("
            "SELECT 1 FROM task_plan_revisions AS r WHERE r.plan_id=p.plan_id) LIMIT 1"
        ).fetchone() is not None

    def _ensure_database(self) -> None:
        key = str(self.path.resolve()).casefold()
        with _READY_DATABASES_GUARD:
            if key in _READY_DATABASES and self.path.is_file():
                return
            _READY_DATABASES.discard(key)
            self._dir.mkdir(parents=True, exist_ok=True)
            database = sqlite3.connect(self.path, timeout=5.0)
            database.row_factory = sqlite3.Row
            try:
                database.execute("PRAGMA foreign_keys=ON")
                database.execute("PRAGMA busy_timeout=5000")
                with schema_migration(
                    database, target=TASK_PLAN_DB_SCHEMA_VERSION, meta_table="task_plan_meta",
                    required={
                        "task_plan_meta": (), "task_plans": ("reminder", "current_step", "approval_deadline"),
                        "task_plan_steps": (), "task_plan_dependencies": (),
                        "task_plan_revisions": (), "task_plan_revision_blobs": (),
                    },
                    data_migration=self._needs_revision_migration,
                ):
                    execute_schema(database,
                    """
                    CREATE TABLE IF NOT EXISTS task_plan_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS task_plans (
                        plan_id TEXT PRIMARY KEY,
                        schema_version INTEGER NOT NULL,
                        title TEXT NOT NULL,
                        description TEXT NOT NULL,
                        user TEXT NOT NULL,
                        source TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        status TEXT NOT NULL,
                        auto_accept INTEGER NOT NULL,
                        approval_deadline INTEGER,
                        reminder TEXT NOT NULL DEFAULT '',
                        revision INTEGER NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        current_step TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS idx_task_plans_status_time
                        ON task_plans(status, updated_at DESC, plan_id);
                    CREATE INDEX IF NOT EXISTS idx_task_plans_claim
                        ON task_plans(status, created_at, plan_id);
                    CREATE TABLE IF NOT EXISTS task_plan_steps (
                        plan_id TEXT NOT NULL,
                        position INTEGER NOT NULL,
                        step_id TEXT NOT NULL,
                        title TEXT NOT NULL,
                        description TEXT NOT NULL,
                        status TEXT NOT NULL,
                        tool_name TEXT,
                        tool_arguments_json TEXT NOT NULL DEFAULT '{}',
                        critical INTEGER NOT NULL,
                        result_json TEXT,
                        error_json TEXT,
                        started_at TEXT NOT NULL DEFAULT '',
                        finished_at TEXT NOT NULL DEFAULT '',
                        PRIMARY KEY(plan_id, step_id),
                        UNIQUE(plan_id, position),
                        FOREIGN KEY(plan_id) REFERENCES task_plans(plan_id) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS task_plan_dependencies (
                        plan_id TEXT NOT NULL,
                        step_id TEXT NOT NULL,
                        depends_on_step_id TEXT NOT NULL,
                        position INTEGER NOT NULL,
                        PRIMARY KEY(plan_id, step_id, depends_on_step_id),
                        FOREIGN KEY(plan_id, step_id)
                            REFERENCES task_plan_steps(plan_id, step_id) ON DELETE CASCADE,
                        FOREIGN KEY(plan_id, depends_on_step_id)
                            REFERENCES task_plan_steps(plan_id, step_id) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS task_plan_revisions (
                        plan_id TEXT NOT NULL,
                        revision INTEGER NOT NULL,
                        plan_json TEXT NOT NULL,
                        note TEXT NOT NULL DEFAULT '',
                        created_at TEXT NOT NULL,
                        PRIMARY KEY(plan_id, revision),
                        FOREIGN KEY(plan_id) REFERENCES task_plans(plan_id) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS task_plan_revision_blobs (
                        plan_id TEXT NOT NULL,
                        digest TEXT NOT NULL,
                        payload TEXT NOT NULL,
                        PRIMARY KEY(plan_id, digest),
                        FOREIGN KEY(plan_id) REFERENCES task_plans(plan_id) ON DELETE CASCADE
                    );
                    """
                    )
                    add_missing_columns(database, "task_plans", {
                        "reminder": "TEXT NOT NULL DEFAULT ''",
                        "current_step": "TEXT NOT NULL DEFAULT ''",
                        "approval_deadline": "INTEGER",
                    })
                    database.execute(
                        "CREATE INDEX IF NOT EXISTS idx_task_plan_approval_deadline "
                        "ON task_plans(approval_deadline, plan_id) "
                        "WHERE status='pending' AND approval_deadline IS NOT NULL"
                    )
                    for row in database.execute(
                        """
                        SELECT plan_id FROM task_plans AS plans
                        WHERE NOT EXISTS (
                            SELECT 1 FROM task_plan_revisions AS revisions
                            WHERE revisions.plan_id=plans.plan_id
                        )
                        ORDER BY plan_id
                        """
                    ).fetchall():
                        plan = self._load(database, str(row["plan_id"]))
                        if plan is not None:
                            self._save_revision(database, plan, note="迁移现有计划")
                enable_wal(database)
                database.execute("PRAGMA synchronous=NORMAL")
                database.commit()
            finally:
                database.close()
            _READY_DATABASES.add(key)

    @contextmanager
    def _connection(self, *, write: bool = False):
        self._ensure_database()
        database = sqlite3.connect(self.path, timeout=5.0)
        database.row_factory = sqlite3.Row
        try:
            database.execute("PRAGMA foreign_keys=ON")
            database.execute("PRAGMA busy_timeout=5000")
            if write:
                database.execute("BEGIN IMMEDIATE")
            else:
                database.execute("PRAGMA query_only=ON")
            yield database
            if write:
                database.commit()
        except BaseException:
            if write:
                database.rollback()
            raise
        finally:
            database.close()

    @staticmethod
    def _save(database: sqlite3.Connection, plan: dict[str, Any], *, approval_deadline: int | None = None) -> None:
        database.execute(
            """
            INSERT INTO task_plans(
                plan_id, schema_version, title, description, user, source,
                session_id, status, auto_accept, approval_deadline, reminder, revision,
                created_at, updated_at, current_step
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(plan_id) DO UPDATE SET
                schema_version=excluded.schema_version,
                title=excluded.title,
                description=excluded.description,
                user=excluded.user,
                source=excluded.source,
                session_id=excluded.session_id,
                status=excluded.status,
                auto_accept=excluded.auto_accept,
                approval_deadline=excluded.approval_deadline,
                reminder=excluded.reminder,
                revision=excluded.revision,
                created_at=excluded.created_at,
                updated_at=excluded.updated_at,
                current_step=excluded.current_step
            """,
            (
                plan["plan_id"], int(plan["schema_version"]),
                _redact_secret_text(str(plan["title"])),
                _redact_secret_text(str(plan["description"])),
                str(plan["user"]), str(plan.get("source") or "cli"),
                str(plan.get("session_id") or "default"), plan["status"],
                1 if plan["auto_accept"] else 0,
                approval_deadline,
                _redact_secret_text(str(plan.get("reminder") or "")),
                int(plan["revision"]), str(plan.get("created_at") or ""),
                str(plan.get("updated_at") or ""), str(plan.get("current_step") or ""),
            ),
        )
        database.execute(
            "DELETE FROM task_plan_dependencies WHERE plan_id=?", (plan["plan_id"],)
        )
        database.execute(
            "DELETE FROM task_plan_steps WHERE plan_id=?", (plan["plan_id"],)
        )
        for position, step in enumerate(plan["steps"]):
            database.execute(
                """
                INSERT INTO task_plan_steps(
                    plan_id, position, step_id, title, description, status,
                    tool_name, tool_arguments_json, critical, result_json,
                    error_json, started_at, finished_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan["plan_id"], position, step["step_id"],
                    _redact_secret_text(str(step["title"])),
                    _redact_secret_text(str(step["description"])),
                    step.get("status", "pending"),
                    step.get("tool_name"),
                    _json_text(_redact_revision_secrets(step.get("tool_arguments") or {})),
                    1 if step.get("critical", True) else 0,
                    _json_text(_redact_revision_secrets(step.get("result")))
                    if step.get("result") is not None else None,
                    _json_text(_redact_revision_secrets(step.get("error")))
                    if step.get("error") is not None else None,
                    str(step.get("started_at") or ""), str(step.get("finished_at") or ""),
                ),
            )
        for step in plan["steps"]:
            for position, dependency in enumerate(step.get("depends_on") or []):
                database.execute(
                    """
                    INSERT INTO task_plan_dependencies(
                        plan_id, step_id, depends_on_step_id, position
                    ) VALUES(?, ?, ?, ?)
                    """,
                    (plan["plan_id"], step["step_id"], dependency, position),
                )

    @staticmethod
    def _save_revision(
        database: sqlite3.Connection,
        plan: dict[str, Any],
        *,
        note: str = "",
    ) -> None:
        plan_id = str(plan["plan_id"])
        snapshot = _externalize_revision_values(
            database,
            plan_id,
            _redact_revision_secrets(plan),
        )
        database.execute(
            """
            INSERT INTO task_plan_revisions(
                plan_id, revision, plan_json, note, created_at
            ) VALUES(?, ?, ?, ?, ?)
            """,
            (
                plan_id,
                int(plan["revision"]),
                _snapshot_text(snapshot),
                _redact_secret_text(str(note or "")),
                _now(),
            ),
        )

    @staticmethod
    def _load(database: sqlite3.Connection, plan_id: str) -> dict[str, Any] | None:
        row = database.execute(
            "SELECT * FROM task_plans WHERE plan_id=?", (plan_id,)
        ).fetchone()
        if row is None:
            return None
        dependency_rows = database.execute(
            """
            SELECT step_id, depends_on_step_id FROM task_plan_dependencies
            WHERE plan_id=? ORDER BY step_id, position
            """,
            (plan_id,),
        ).fetchall()
        step_rows = database.execute(
            "SELECT * FROM task_plan_steps WHERE plan_id=? ORDER BY position", (plan_id,)
        ).fetchall()
        return PlanStore._decode_plan(row, dependency_rows, step_rows)

    @staticmethod
    def _decode_plan(row, dependency_rows, step_rows) -> dict[str, Any]:
        dependencies: dict[str, list[str]] = {}
        for dependency in dependency_rows:
            dependencies.setdefault(str(dependency["step_id"]), []).append(
                str(dependency["depends_on_step_id"])
            )
        steps = []
        for step in step_rows:
            step_status = str(step["status"])
            legacy_paused = step_status == "paused"
            steps.append({
                "step_id": str(step["step_id"]),
                "title": str(step["title"]),
                "description": str(step["description"]),
                "status": "pending" if legacy_paused else step_status,
                "depends_on": dependencies.get(str(step["step_id"]), []),
                "tool_name": step["tool_name"],
                "tool_arguments": _json_value(step["tool_arguments_json"], {}),
                "critical": bool(step["critical"]),
                "result": None if legacy_paused else _json_value(step["result_json"], None),
                "error": None if legacy_paused else _json_value(step["error_json"], None),
                "started_at": "" if legacy_paused else str(step["started_at"] or ""),
                "finished_at": "" if legacy_paused else str(step["finished_at"] or ""),
            })
        return {
            "schema_version": int(row["schema_version"]),
            "plan_id": str(row["plan_id"]),
            "title": str(row["title"]),
            "description": str(row["description"]),
            "user": str(row["user"]),
            "source": str(row["source"]),
            "session_id": str(row["session_id"]),
            "status": str(row["status"]),
            "auto_accept": bool(row["auto_accept"]),
            **({"approval_deadline": row["approval_deadline"]} if row["approval_deadline"] is not None else {}),
            "reminder": str(row["reminder"] or ""),
            "revision": int(row["revision"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "current_step": str(row["current_step"] or ""),
            "steps": steps,
        }

    def create(self, plan: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            _validate_plan(plan)
            _validate_sensitive_argument_change(plan)
            if plan.get("user") != self.user:
                raise PlanValidationError(
                    f"计划用户与存储用户不一致：{plan.get('user')!r} != {self.user!r}"
                )
            try:
                with self._connection(write=True) as database:
                    if self._load(database, plan["plan_id"]) is not None:
                        raise PlanConflictError(f"计划已存在：{plan['plan_id']}")
                    self._save(database, plan)
                    self._save_revision(database, plan, note="创建计划")
                    stored = self._load(database, plan["plan_id"])
                    if stored is None:
                        raise PlanError(f"计划保存后无法读取：{plan['plan_id']}")
            except sqlite3.Error as exc:
                raise PlanError(f"任务计划数据库不可用：{exc}") from exc
            return stored

    def read(self, plan_id: str) -> dict[str, Any]:
        with self._lock:
            try:
                with self._connection() as database:
                    data = self._load(database, plan_id)
            except sqlite3.Error as exc:
                raise PlanError(f"任务计划数据库不可用：{exc}") from exc
            if data is None:
                raise PlanNotFoundError(f"计划不存在：{plan_id}")
            return data

    def list_plans(self, *, statuses: tuple[str, ...] = (), source: str | None = None,
                   session_id: str | None = None) -> list[dict[str, Any]]:
        """Read scoped plans, steps and dependencies in three queries, not N+1."""
        clauses, parameters = [], []
        if statuses:
            clauses.append("p.status IN (" + ",".join("?" for _ in statuses) + ")")
            parameters.extend(statuses)
        for name, value in (("source", source), ("session_id", session_id)):
            if value is not None:
                clauses.append(f"p.{name}=?")
                parameters.append(value)
        where = " AND ".join(clauses) or "1=1"
        with self._lock:
            try:
                with self._connection() as database:
                    rows = database.execute(f"SELECT p.* FROM task_plans p WHERE {where} ORDER BY p.plan_id", parameters).fetchall()
                    if not rows:
                        return []
                    steps: dict[str, list[Any]] = {}
                    dependencies: dict[str, list[Any]] = {}
                    for table, grouping, order in (
                        ("task_plan_steps", steps, "d.position"),
                        ("task_plan_dependencies", dependencies, "d.step_id,d.position"),
                    ):
                        for row in database.execute(
                            f"SELECT d.* FROM {table} d JOIN task_plans p ON p.plan_id=d.plan_id "
                            f"WHERE {where} ORDER BY d.plan_id,{order}", parameters):
                            grouping.setdefault(str(row["plan_id"]), []).append(row)
                    return [self._decode_plan(row, dependencies.get(str(row["plan_id"]), []),
                                              steps.get(str(row["plan_id"]), [])) for row in rows]
            except sqlite3.Error as exc:
                raise PlanError(f"任务计划数据库不可用：{exc}") from exc

    def first_approved_plan_id(self, *, include_expired: bool = False,
                               exclude: tuple[str, ...] = ()) -> str | None:
        """Return only the next runnable id for the scheduler hot path."""

        skip = (" AND plan_id NOT IN (" + ",".join("?" for _ in exclude) + ")") if exclude else ""
        with self._lock:
            try:
                with self._connection() as database:
                    row = database.execute(
                        "SELECT plan_id FROM task_plans WHERE status='approved'" + skip
                        + " ORDER BY created_at, plan_id LIMIT 1", exclude,
                    ).fetchone()
                    if row is None and include_expired:
                        row = database.execute(
                            "SELECT plan_id FROM task_plans WHERE status='pending' AND approval_deadline<=?"
                            + skip + " ORDER BY approval_deadline, plan_id LIMIT 1", (time.time(), *exclude),
                        ).fetchone()
            except sqlite3.Error as exc:
                raise PlanError(f"任务计划数据库不可用：{exc}") from exc
        return str(row["plan_id"]) if row is not None else None

    def arm_approval_timeout(self, plan_id: str, revision: int, cancel_event: threading.Event) -> None:
        def arm(plan):
            if cancel_event.is_set() or plan["status"] != "pending" or plan["revision"] != revision:
                raise PlanConflictError("计划已停止、修改或不再待批准")
            return plan

        try:
            self.update(plan_id, arm, note="启用审批超时续跑",
                        approval_deadline=ceil(time.time()) + APPROVAL_WAIT_SECONDS)
        except (PlanConflictError, PlanNotFoundError):
            return

    def disarm_approval_timeout(self, plan_id: str) -> None:
        def disarm(plan):
            if not plan.get("approval_deadline"):
                raise PlanConflictError("计划没有待执行的审批超时")
            return plan

        try:
            self.update(plan_id, disarm, note="停止审批超时续跑")
        except (PlanConflictError, PlanNotFoundError):
            return

    def update(
        self,
        plan_id: str,
        mutator: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        *,
        note: str = "",
        approval_deadline: int | None = None,
        skip_unchanged: bool = False,
        executor_id: str | None = None,
        transition: Callable[[dict[str, Any], ExecutionSlot], None] | None = None,
        require_idle: bool = False,
    ) -> dict[str, Any]:
        """Apply a normal mutator or one in-place plan/lease transition atomically."""
        if (mutator is None) == (transition is None):
            raise PlanError("需要且只允许一个计划更新操作")
        with self._lock:
            try:
                with self._connection(write=True) as database:
                    current = self._load(database, plan_id)
                    if current is None:
                        raise PlanNotFoundError(f"计划不存在：{plan_id}")
                    # Mutators are allowed to update the supplied dictionary in
                    # place.  Keep an immutable snapshot for all comparisons;
                    # otherwise a newly inserted credential can overwrite the
                    # very object used as the validation baseline.
                    original = copy.deepcopy(current)
                    expected_revision = int(original.get("revision", 1))
                    original_source = original.get("source")
                    original_session_id = original.get("session_id")
                    slot = ExecutionSlot(database, plan_id)
                    if executor_id is not None:
                        slot.require_owner(executor_id)
                    if require_idle:
                        slot.require_idle()
                    if transition is not None:
                        transition(current, slot)
                        updated = current
                    else:
                        assert mutator is not None
                        updated = mutator(current)
                    if not isinstance(updated, dict):
                        raise PlanError("mutator 必须返回 dict")
                    if updated.get("plan_id") != plan_id:
                        raise PlanValidationError("更新不能修改 plan_id")
                    if updated.get("user") != self.user:
                        raise PlanValidationError("更新不能修改计划所属用户")
                    if (
                        updated.get("source") != original_source
                        or updated.get("session_id") != original_session_id
                    ):
                        raise PlanValidationError(
                            "更新不能修改计划所属对话空间"
                        )
                    if (slot.owner and executor_id is None and updated["status"] == "approved"
                            and original["status"] != "approved"):
                        raise ExecutionBusy()
                    if executor_id is not None and updated["status"] != "pending":
                        # Web startup rollback must not re-arm a concurrently cancelled approval.
                        approval_deadline = None
                    if (skip_unchanged and updated == original
                            and (approval_deadline is None or approval_deadline == original.get("approval_deadline"))):
                        return original
                    updated["revision"] = expected_revision + 1
                    updated["updated_at"] = _now()
                    updated.pop("approval_deadline", None)
                    if approval_deadline is not None:
                        updated["approval_deadline"] = approval_deadline
                    _validate_plan(updated)
                    _validate_sensitive_argument_change(updated, current=original)
                    actual = database.execute(
                        "SELECT revision FROM task_plans WHERE plan_id=?", (plan_id,)
                    ).fetchone()
                    if actual is None or int(actual["revision"]) != expected_revision:
                        raise PlanConflictError(f"计划版本冲突：{plan_id}")
                    self._save(database, updated, approval_deadline=approval_deadline)
                    self._save_revision(
                        database,
                        updated,
                        note=note or f"revision {updated['revision']} 更新",
                    )
                    stored = self._load(database, plan_id)
                    if stored is None:
                        raise PlanError(f"计划保存后无法读取：{plan_id}")
                    return stored
            except sqlite3.Error as exc:
                raise PlanError(f"任务计划数据库不可用：{exc}") from exc

    def delete(self, plan_id: str, *, completed_revision: int | None = None,
               source: str | None = None, session_id: str | None = None) -> bool:
        with self._lock:
            try:
                with self._connection(write=True) as database:
                    ExecutionSlot(database, plan_id).require_idle()
                    if completed_revision is not None:
                        current = self._load(database, plan_id)
                        if (current is None or current["status"] != "completed"
                                or current["revision"] != completed_revision
                                or (source is not None and current["source"] != source)
                                or (session_id is not None and current["session_id"] != session_id)):
                            return False
                    result = database.execute(
                        "DELETE FROM task_plans WHERE plan_id=?", (plan_id,)
                    )
                    return result.rowcount > 0
            except sqlite3.Error as exc:
                raise PlanError(f"任务计划数据库不可用：{exc}") from exc

    def list_revisions(self, plan_id: str) -> list[dict[str, Any]]:
        with self._lock:
            try:
                with self._connection() as database:
                    if self._load(database, plan_id) is None:
                        raise PlanNotFoundError(f"计划不存在：{plan_id}")
                    return [
                        {
                            "plan_id": str(row["plan_id"]),
                            "revision": int(row["revision"]),
                            "note": str(row["note"] or ""),
                            "created_at": str(row["created_at"]),
                        }
                        for row in database.execute(
                            """
                            SELECT plan_id, revision, note, created_at
                            FROM task_plan_revisions
                            WHERE plan_id=?
                            ORDER BY revision DESC
                            """,
                            (plan_id,),
                        ).fetchall()
                    ]
            except sqlite3.Error as exc:
                raise PlanError(f"任务计划数据库不可用：{exc}") from exc

    def get_revision(self, plan_id: str, revision: int) -> dict[str, Any]:
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise PlanValidationError("revision 必须是正整数")
        with self._lock:
            try:
                with self._connection() as database:
                    if self._load(database, plan_id) is None:
                        raise PlanNotFoundError(f"计划不存在：{plan_id}")
                    row = database.execute(
                        """
                        SELECT plan_json FROM task_plan_revisions
                        WHERE plan_id=? AND revision=?
                        """,
                        (plan_id, revision),
                    ).fetchone()
                    if row is None:
                        raise PlanNotFoundError(
                            f"计划 {plan_id} 的 revision {revision} 不存在"
                        )
                    plan = _snapshot_value(row["plan_json"])
                    if not isinstance(plan, dict):
                        raise PlanError(
                            f"计划 {plan_id} 的 revision {revision} 快照损坏"
                        )
                    plan = _restore_revision_values(database, plan_id, plan)
            except sqlite3.Error as exc:
                raise PlanError(f"任务计划数据库不可用：{exc}") from exc
            _validate_plan(plan)
            if plan.get("plan_id") != plan_id or plan.get("user") != self.user:
                raise PlanError(f"计划 {plan_id} 的 revision {revision} 身份不一致")
            return plan

    def rollback(
        self,
        plan_id: str,
        plan_revision: int,
        *,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        snapshot = self.get_revision(plan_id, plan_revision)
        if _contains_revision_redaction(snapshot):
            raise PlanValidationError(
                "该历史 revision 含已脱敏的旧凭据，不能安全回滚；"
                "请编辑当前计划并改用环境变量名或安全引用"
            )

        def restore(current: dict[str, Any]) -> dict[str, Any]:
            current_status = str(current.get("status") or "")
            if current_status not in ROLLBACK_SAFE_PLAN_STATUSES:
                raise PlanValidationError(
                    f"计划 {plan_id} 当前状态为 {current_status!r}，"
                    "只能在 pending/paused/failed 状态回滚"
                )
            if expected_revision is not None:
                if (
                    isinstance(expected_revision, bool)
                    or not isinstance(expected_revision, int)
                    or expected_revision < 1
                ):
                    raise PlanValidationError("current_revision 必须是正整数")
                if int(current.get("revision", 0)) != expected_revision:
                    raise PlanConflictError("计划版本已变化，请重新读取后再回滚")
            restored = json.loads(_json_text(snapshot))
            restored["plan_id"] = current["plan_id"]
            restored["user"] = current["user"]
            restored["status"] = current_status

            restored_steps = {
                str(step.get("step_id") or ""): step
                for step in restored.get("steps") or []
                if isinstance(step, dict)
            }
            for current_step in current.get("steps") or []:
                if not isinstance(current_step, dict) or current_step.get("status") != "completed":
                    continue
                step_id = str(current_step.get("step_id") or "")
                if step_id not in restored_steps:
                    raise PlanValidationError(
                        f"不能回滚到缺少已完成步骤 {step_id!r} 的 revision"
                    )
                restored_steps[step_id].clear()
                restored_steps[step_id].update(json.loads(_json_text(current_step)))

            for step in restored.get("steps") or []:
                if not isinstance(step, dict) or step.get("status") != "running":
                    continue
                step["status"] = "pending"
                step["result"] = None
                step["error"] = None
                step["started_at"] = ""
                step["finished_at"] = ""

            runnable_step_ids = [
                str(step.get("step_id") or "")
                for step in restored.get("steps") or []
                if isinstance(step, dict) and step.get("status") == "pending"
            ]
            if str(restored.get("current_step") or "") not in runnable_step_ids:
                restored["current_step"] = runnable_step_ids[0] if runnable_step_ids else ""
            return restored

        return self.update(
            plan_id,
            restore,
            note=f"回滚到 revision {plan_revision}", require_idle=True,
        )

    def execution_owner(self, plan_id: str) -> dict[str, Any] | None:
        try:
            with self._lock, self._connection() as db:
                return ExecutionSlot(db, plan_id).owner
        except sqlite3.Error as exc:
            raise PlanError(f"任务计划数据库不可用：{exc}") from exc

    def finish_execution(self, plan_id: str, executor_id: str, *, deferred=False,
                         startup_failed=False, waiting: str = "") -> None:
        _finish_execution(self, plan_id, executor_id, deferred=deferred,
                          startup_failed=startup_failed, waiting=waiting)

    def retire_drained(self, plan_id: str, *, scope: tuple[str, str] | None = None) -> None:
        _retire_drained(self, plan_id, scope=scope)

    def recover_interrupted(self) -> list[str]:
        """Inspect process and dependency liveness outside the plan write lock."""
        with self._lock, self._connection() as db:
            ids = [row[0] for row in db.execute(
                "SELECT plan_id FROM task_plan_steps WHERE status='running' UNION "
                "SELECT substr(key,11) FROM task_plan_meta WHERE key GLOB 'execution:plan_*' ORDER BY 1"
            )]
        recovered = []
        for plan_id in ids:
            owner = self.execution_owner(plan_id)
            if owner and (not owner_dead(owner) or owner["phase"] == "unconfirmed_tool"
                          or dependencies_live(self, self.read(plan_id), owner)):
                continue

            def recover(plan, slot):
                if slot.owner != owner:
                    raise StaleExecution("恢复期间执行归属已变化")
                if owner:
                    settle(plan, owner)
                    slot.release()
                if plan["status"] not in {"completed", "cancelled", "failed"}:
                    for step in plan["steps"]:
                        if step["status"] == "running":
                            reset_step(step)
                            plan["status"] = "paused"

            try:
                self.update(plan_id, transition=recover, skip_unchanged=True,
                            note="启动恢复中断计划")
                recovered.append(plan_id)
            except (StaleExecution, PlanNotFoundError):
                continue
        return recovered
