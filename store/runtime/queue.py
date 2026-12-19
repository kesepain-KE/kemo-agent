"""Persistent business queue; all model execution belongs to AgentScheduler."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from contextlib import suppress
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import psutil
import yaml
from agents._runtime.resources import AgentCapabilityError, build_agent_tool_registry
from run.agents import (
    AgentError, AgentQueueError, AgentRunError, TaskLedger,
    discover_agents, find_agent_scheduler, get_agent_scheduler, validate_json_schema,
)
from run.config import ConfigError, UserDataError, load_config, read_yaml_object, resolve_agent_model, user_dir
from run.extensions import ModuleRuntimeCancelled, ModuleRuntimeTimeout, module_execution_lock
from run.tools import ToolError

from . import bindings, deployment, installer, references
from .contracts import StoreError, digest, dumps, now, validate_answers
from .packages import cached_package, project_payload, read_payload
from .state import ACTIVE, SOURCE, State, check_private, guarded, private_directory, private_yaml, session

_LOG = logging.getLogger(__name__)
DEFAULT_AGENT = "capability_installer"
RETRYABLE = {"install_failed", "verification_failed", "agent_unavailable"}
TERMINAL = {*deployment.OUTCOMES.values(), "succeeded", "failed", "rolled_back", "rollback_failed", "cancelled", "interrupted_unknown", "blocked"}
_SUBMISSION = "能力市场：按已确认计划核查并应用事务。"
_ACTIONS = {"install", "update", "uninstall", "repair", "materialize"}
_PUBLIC = {"setup_stage", "setup_status", "runtime_status", "setup_attempt", "install_status",
           "store_task_id", "package_id", "name", "action", "status", "source", "session_id", "agent_task_id",
           "agent_name", "created_at", "from_version", "to_version", "restart_required", "error_code"}
_EXECUTIONS = {}
_EXECUTIONS_LOCK = threading.Lock()


def _input(action):
    return {"task": _SUBMISSION, "action": "install" if action == "materialize" else action}


def fingerprint(definition):
    value = asdict(definition)
    for k in ("directory", "manifest_path", "config_path", "timeout"):
        value.pop(k)
    return digest(dumps(value).encode())


def _eligible(root, user, config, definition):
    if (not definition.enabled or definition.executor != "builtin:llm" or definition.execution != "sync"
            or set(definition.capabilities.plugin_tools) != {"store_manage"}
            or definition.capabilities.inherit_main_history or definition.capabilities.inherit_current_request
            or definition.capabilities.shared_skills or definition.capabilities.user_skills
            or definition.capabilities.knowledge_scopes or definition.capabilities.global_expand
            or definition.capabilities.shared_expand or definition.capabilities.user_expand
            or definition.capabilities.knowledge_body_access != "none"):
        return "需要普通同步代理、独立上下文，且工具白名单仅包含 store_manage"
    try:
        for action in ("install", "update", "uninstall", "repair"):
            validate_json_schema(_input(action), definition.input_schema)
        if set(build_agent_tool_registry(root, user, definition, config).tools) != {"store_manage"}:
            return "当前用户配置没有授权市场工具"
    except (AgentRunError, AgentCapabilityError, ToolError):
        return "安装代理的输入合同或工具权限不符合要求"
    return ""


def _definition(root, user, agent):
    try:
        config = load_config(user, root)
        definition = discover_agents(root, user).get(agent)
        reason = _eligible(root, user, config, definition)
        if reason:
            raise StoreError("agent_unavailable", reason, 409)
        return definition, config
    except (AgentError, ConfigError, OSError):
        raise StoreError("agent_unavailable", "安装代理或本机配置不可用", 409) from None


def _staged(state, user, task_id, has_secrets=False):
    folder = "secrets" if has_secrets else "staging"
    return guarded(state.directory, f"users/{user}/{folder}/{task_id}.yaml")


def _forget(state, task):
    if task.get("has_submission"):
        _staged(state, task["user"], task["store_task_id"], task.get("has_secrets", False)).unlink(missing_ok=True)


def _recoverable_failure(task):
    return task["status"] in {"failed", "rolled_back"} and task.get("error_code") in RETRYABLE


def _retry_mode(task):
    if _recoverable_failure(task) and not task.get("reconfirmed_by"):
        if task.get("has_submission"):
            return "confirm"
        if task.get("can_retry"):
            return "retry"
    return None


def _record_end(state, db, task, status, *, code=None):
    task.update(status=status, completed_at=now())
    if code:
        task["error_code"] = code
    else:
        task.pop("error_code", None)
    retry = _recoverable_failure(task) and not task.get("has_submission")
    task["can_retry"] = retry
    state.save_task(db, task)
    if not retry and status not in {"interrupted_unknown", "rollback_failed"}:
        _forget(state, task)


class Execution:
    """One task-local capability, reachable only with the scheduler's trusted context."""

    def __init__(self, queue, task, payload, submissions):
        self.queue, self.task, self.payload = queue, task, payload
        self.submissions = submissions
        self.lock = threading.Lock()
        self.closed = False
        self.error = None
        self.result = None

    def invoke(self, action, cancel_event):
        with self.lock:
            if self.closed:
                raise StoreError("agent_unavailable", "市场执行已关闭", 409)
            if action == "inspect":
                return {"ok": True, "action": _input(self.task["action"])["action"], "package_id": self.task["package_id"],
                        "version": self.task["version"], "sha256": self.task.get("package_sha256"),
                        "targets": self.task["targets"], "permissions": self.task["permissions"],
                        "network_domains": self.task["network_domains"], "install_scope": self.task["install_scope"]}
            if action != "apply":
                raise StoreError("invalid_request", "不支持的市场原语")
            if self.error:
                return {"ok": False, "code": self.error.code, "effects": self.error.effects}
            if self.result is None:
                try:
                    self.result = installer.apply(self.queue.state, self.task, self.payload, self.submissions, cancel_event)
                except StoreError as exc:
                    self.error = exc
                    return {"ok": False, "code": exc.code, "effects": exc.effects}
            return {"ok": True, **self.result}


def invoke(context, action, **fields):
    root = Path(context["root"]).resolve()
    user, source, sid, aid = (context.get(k) for k in ("user", "source", "session_id", "task_id"))
    if context.get("caller") != "subagent" or source != SOURCE or not isinstance(user, str):
        raise StoreError("agent_unavailable", "市场工具只接受已确认的市场执行", 403)
    row = State(root).bound(user, aid, source, sid)
    if not row or row["agent_name"] != context.get("agent") or row["status"] not in ACTIVE:
        raise StoreError("agent_unavailable", "市场执行归属不匹配", 403)
    with _EXECUTIONS_LOCK:
        execution = _EXECUTIONS.get((root, row["store_task_id"]))
    if not execution:
        raise StoreError("agent_unavailable", "市场执行句柄不在当前进程", 409)
    if row["status"] == "deploying":
        with execution.lock:
            if execution.closed:
                raise StoreError("agent_unavailable", "部署已退出", 409)
            return deployment.invoke(execution, action, context, fields)
    return execution.invoke(action, context["cancel_event"])


class Queue:
    def __init__(self, state, catalog):
        self.state, self.catalog = state, catalog
        self.started = psutil.Process(os.getpid()).create_time()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = None
        self.lock = threading.Lock()

    def start(self):
        with self.lock:
            if self.stop.is_set() or (self.thread and self.thread.is_alive()):
                return
            self.thread = threading.Thread(target=self._serve, name="market-queue", daemon=True)
            self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join(2)

    def notify(self):
        self.start()
        self.wake.set()

    def _settings_agent(self, db, user):
        row = db.execute("SELECT agent FROM settings WHERE user=?", (user,)).fetchone()
        return row["agent"] if row else DEFAULT_AGENT

    def settings(self, user):
        with self.state.db() as db:
            agent = self._settings_agent(db, user)
            enhanced = deployment.enabled(db)
        try:
            config = load_config(user, self.state.root)
            definitions = discover_agents(self.state.root, user).agents.values()
        except (AgentError, ConfigError, OSError):
            raise StoreError("agent_unavailable", "无法读取本机安装代理", 409) from None
        result = []
        for definition in definitions:
            reason = _eligible(self.state.root, user, config, definition)
            try:
                model = resolve_agent_model(config, definition.model_profile)
            except ConfigError:
                model = definition.model_profile
            result.append({"name": definition.name, "eligible": not reason, "reason": reason,
                           "model": model, "execution": definition.execution, "version": definition.version,
                           "tools": list(definition.capabilities.plugin_tools), "input_schema": definition.input_schema,
                           "output_schema": definition.output_schema})
        return {"enhanced_installer_enabled": enhanced, "agent_name": agent, "default_agent_name": DEFAULT_AGENT, "agents": result}

    def save_settings(self, user, agent, enhanced=None):
        _definition(self.state.root, user, agent)
        with self.state.db(write=True) as db:
            if enhanced is not None:
                db.execute("INSERT OR REPLACE INTO metrics VALUES (?,?)", (deployment.SETTING, str(int(enhanced))))
            db.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT (user) DO UPDATE SET agent=excluded.agent", (user, agent))
        return {"ok": True}

    @staticmethod
    def _max_pending(config):
        section = config.get("store", {})
        if not isinstance(section, dict):
            raise StoreError("invalid_request", "全局 store 配置必须是对象")
        value = section.get("max_pending_tasks", 8)
        if type(value) is not int or not 1 <= value <= 64:
            raise StoreError("invalid_request", "store.max_pending_tasks 须为 1～64")
        return value

    def _capacity(self, db):
        config = read_yaml_object(self.state.root / "config/global_config.yaml")
        count = db.execute("SELECT count(*) FROM tasks WHERE status='queued'").fetchone()[0]
        if count >= self._max_pending(config):
            raise StoreError("queue_full", "安装队列已满", 409)
        peak = db.execute("SELECT value FROM metrics WHERE name='queue_peak'").fetchone()
        if count + 1 > (int(peak[0]) if peak else 0):
            db.execute("INSERT INTO metrics VALUES ('queue_peak',?) ON CONFLICT (name) DO UPDATE SET value=excluded.value",
                       (str(count + 1),))

    def confirm(self, user, body, *, materialize_binding=None):
        state = self.state
        task_id = "store-task-" + uuid4().hex
        staged = None
        try:
            with bindings.gate(state), state.db(write=True) as db:
                duplicate = db.execute("SELECT * FROM tasks WHERE user=? AND request=?", (user, body.request_id)).fetchone()
                if duplicate:
                    if materialize_binding is not None:
                        previous = state.task(duplicate)
                        if previous["action"] != "materialize" or previous["binding_id"] != materialize_binding:
                            raise StoreError("request_conflict", "该请求 ID 已用于其他安装操作", 409)
                    return {"store_task_id": duplicate["id"]}
                plan = state.preview(db, user, body.preview_id)
                if materialize_binding is not None and (
                    plan["action"] != "materialize" or plan["binding_id"] != materialize_binding
                ):
                    raise StoreError("preview_expired", "初始化预览不属于该绑定，请重新预览", 409)
                if plan["action"] not in _ACTIONS:
                    raise StoreError("preview_expired", "不是安装确认所需的预览", 409)
                prior = None
                if retry_from := plan.get("retry_from"):
                    prior = self._read_task(state, db, user, retry_from)
                    if _retry_mode(prior) != "confirm":
                        raise StoreError("task_not_retryable", "原任务已重新确认，不能重复入队", 409)
                if not body.keep_data:
                    raise StoreError("unsupported_scope", "当前卸载保留配置和用户数据，不支持删除数据")
                if plan.get("package_sha256") and plan["action"] != "uninstall":
                    cached_package(state, plan["package_sha256"])
                self._check_origin(db, user, plan)
                installer.check_plan(state, db, user, plan)
                references.release_exited(state, db)
                validate_answers(plan["questions_schema"], body.answers)
                validate_answers(plan["secret_questions_schema"], body.secret_answers)
                definition, config = _definition(state.root, user, self._settings_agent(db, user))
                if plan.get("setup"):
                    if not body.authorize_setup:
                        raise StoreError("setup_consent_required", "需要单独确认本次外部部署", 409)
                    plan["setup_digest"] = deployment.authorize(db, state.root, user, definition, config)
                self._capacity(db)
                data = {**plan, "created_at": now(), "agent_name": definition.name,
                        "agent_digest": fingerprint(definition), "source": SOURCE, "session_id": session(user)}
                if body.answers or body.secret_answers:
                    has_secrets = bool(body.secret_answers)
                    path = _staged(state, user, task_id, has_secrets)
                    path.parent.parent.mkdir(parents=True, exist_ok=True)
                    private_directory(path.parent, require_windows_acl=has_secrets)
                    staged = path
                    private_yaml(path, {"answers": body.answers, "sensitive": body.secret_answers}, secret=has_secrets)
                    data.update(has_submission=True, has_secrets=has_secrets)
                db.execute("INSERT INTO tasks (id,user,request,status,value) VALUES (?,?,?,'queued',?)",
                           (task_id, user, body.request_id, dumps(data)))
                if prior:
                    prior["reconfirmed_by"] = task_id
                    state.save_task(db, prior)
                db.execute("DELETE FROM previews WHERE id=?", (body.preview_id,))
        except BaseException:
            if staged:
                staged.unlink(missing_ok=True)
            raise
        self.notify()
        return {"store_task_id": task_id}

    def _check_origin(self, db, user, plan):
        if plan["source_id"] == "local" or plan["action"] not in {"install", "update"}:
            return
        origin = self.catalog.source(db, user, plan["source_id"])
        if not origin["enabled"] or origin["status"] != "ready" or not any(
            row["version"] == plan["version"] and row["sha256"] == plan["package_sha256"] and not row.get("method")
            for row in self.catalog.candidates(origin, plan["package_id"], available_only=True)
        ):
            raise StoreError("permission_changed", "来源或包摘要已变化，请重新预览并确认", 409)

    def _serve(self):
        directory = self.state.directory
        directory.mkdir(parents=True, exist_ok=True)
        while not self.stop.is_set():
            try:
                with module_execution_lock(directory, timeout=.5, cancel_event=self.stop):
                    self._recover()
                    while not self.stop.is_set():
                        task = self._next()
                        if task:
                            self._execute(task)
                        else:
                            self.wake.wait(.5)
                            self.wake.clear()
            except ModuleRuntimeTimeout:
                # Another Web worker owns the service slot and consumes the same queue.
                continue
            except ModuleRuntimeCancelled:
                return
            except (OSError, sqlite3.Error, StoreError):
                _LOG.error("能力市场队列存储失败，未自动重放活动任务")
                self.stop.wait(2)

    def _recover(self):
        state = self.state
        with bindings.gate(state, cancel_event=self.stop), state.db(write=True) as db:
            references.release_exited(state, db)
            for row in db.execute("SELECT * FROM tasks WHERE status IN ('preparing','installing','verifying','deploying')"):
                task = state.task(row)
                if task.get("committed") and task.get("setup"):
                    if not installer.recovered_commit(state, db, task):
                        task["setup_result"] = "unknown"
                    deployment.finish(state, db, task, code="setup_interrupted")
                    _forget(state, task)
                elif task["status"] == "preparing":
                    if task.get("cancel_requested"):
                        _record_end(state, db, task, "cancelled")
                    else:
                        task["status"] = "queued"
                        task.pop("started_at", None)
                        db.execute("UPDATE tasks SET agent_task=NULL WHERE id=?", (task["store_task_id"],))
                        state.save_task(db, task)
                elif installer.recovered_commit(state, db, task):
                    _record_end(state, db, task, "succeeded")
                else:
                    _record_end(state, db, task, "interrupted_unknown", code="task_interrupted_unknown")
                    _forget(state, task)

    @staticmethod
    def _turns(db):
        last = db.execute("SELECT value FROM metrics WHERE name='last_user'").fetchone()
        user = last[0] if last else ""
        remaining = list(db.execute("SELECT * FROM tasks WHERE status='queued' ORDER BY seq"))
        while remaining:
            i = next((i for i, task in enumerate(remaining) if task["user"] != user), 0)
            row = remaining.pop(i)
            user = row["user"]
            yield row

    def _next(self):
        state = self.state
        with state.db(write=True) as db:
            row = next(self._turns(db), None)
            if row is None:
                return None
            task = state.task(row)
            if task.get("committed") and task.get("setup"):
                task.update(status="deploying", setup_status="deploying", setup_started_at=now())
            else:
                task.update(status="preparing", started_at=now())
            state.save_task(db, task)
            db.execute("INSERT INTO metrics VALUES ('last_user',?) ON CONFLICT (name) DO UPDATE SET value=excluded.value",
                       (task["user"],))
            return task

    def _execute(self, task):
        state, root = self.state, self.state.root
        user, task_id, sid = task["user"], task["store_task_id"], task["session_id"]
        deploying = task["status"] == "deploying"
        ledger = None
        error = None
        execution = None
        aid = None
        try:
            user_dir(user, root)
            ledger = TaskLedger(root, user)
            definition, config = _definition(root, user, task["agent_name"])
            if fingerprint(definition) != task["agent_digest"]:
                raise StoreError("permission_changed", "安装代理定义变化，未运行旧快照", 409)
            with bindings.gate(state, cancel_event=self.stop), state.db() as db:
                current = self._read_task(state, db, user, task_id)
                if current.get("cancel_requested"):
                    raise StoreError("cancelled", "已取消市场执行", 409)
                self._check_origin(db, user, task)
                if task.get("setup"):
                    if deployment.authorize(db, root, user, definition, config) != task.get("setup_digest"):
                        raise StoreError("permission_changed", "增强部署定义已变化", 409)
                if deploying:
                    deployment.check_binding(state, db, task)
                else:
                    installer.check_plan(state, db, user, task)
            payload = None
            if task["action"] != "uninstall":
                payload, _ = read_payload(state, cached_package(state, task["package_sha256"]),
                                          user=user, version=self.catalog.version, scope=task["install_scope"])
                from .service import questionnaire_digest
                meta = payload.metadata(user)
                payload = project_payload(payload, user, task["materialization_users"], materialize=task["action"] == "materialize")
                if (payload.components != task["components"] or meta["manifest_digest"] != task["manifest_digest"]
                        or questionnaire_digest(payload) != task["questionnaire_digest"]):
                    raise StoreError("permission_changed", "包的安装计划已改变，未运行旧快照", 409)
            data = {}
            if task.get("has_submission") and not deploying:
                path = _staged(state, user, task_id, task["has_secrets"])
                if task["has_secrets"]:
                    check_private(path.parent)
                    check_private(path, directory=False)
                data = yaml.safe_load(path.read_text("utf-8"))
                if not isinstance(data, dict):
                    raise StoreError("invalid_answers", "确认时的问卷快照已失效", 409)
                validate_answers(task["questions_schema"], data.get("answers", {}))
                validate_answers(task["secret_questions_schema"], data.get("sensitive", {}))
            if deploying:
                deployment.inspection(state, task, payload)
            execution = Execution(self, task, payload, {False: data.get("answers", {}), True: data.get("sensitive", {})})
            with _EXECUTIONS_LOCK:
                _EXECUTIONS[(root, task_id)] = execution
            scheduler = get_agent_scheduler(root, user, config=config)
            aid = scheduler.submit(
                definition.name, {**_input(task["action"]), **({"task": "已确认外部部署；只执行部署阶段，先 inspect。"}
                                                              if deploying else {})}, allow_sync=True, source=SOURCE, session_id=sid,
                config=config, store_submission=(task_id, task["agent_digest"]), event_callback=lambda _event: None,
            )
            with suppress(AgentRunError, AgentQueueError):
                scheduler.wait(aid, source=SOURCE, session_id=sid)
            while scheduler.has_local_task(aid, source=SOURCE, session_id=sid):
                threading.Event().wait(.1)
        except StoreError as exc:
            error = exc
        except (AgentError, AgentRunError, AgentQueueError, UserDataError, OSError, ValueError, yaml.YAMLError):
            error = StoreError("agent_unavailable", "市场执行未能启动或已退出", 409)
        finally:
            if execution:
                with execution.lock:
                    execution.closed = True
                with _EXECUTIONS_LOCK:
                    _EXECUTIONS.pop((root, task_id), None)

        record = ledger.get(aid, SOURCE, sid) if aid and ledger and ledger.path.exists() else None
        with state.db(write=True) as db:
            current = state.task(db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())
            error = (execution.error if execution else None) or error
            if deploying:
                if current.get("setup_result") == "deployed" and (
                        not installer.recovered_commit(state, db, current) or not record or record.get("execution_live")):
                    current["setup_result"] = "unknown"
                deployment.finish(state, db, current, code=error.code if error else None)
            elif current.get("committed") and current.get("setup"):
                _forget(state, current)
                deployment.enqueue(state, db, current)
            elif current.get("committed"):
                _record_end(state, db, current, "succeeded")
            elif error and error.effects == "unknown":
                _record_end(state, db, current, "rollback_failed", code=error.code)
                _forget(state, current)
            elif error and error.effects == "rolled_back":
                cancelled = (error.code == "cancelled" or bool(current.get("cancel_requested"))
                             or bool(record and record["status"] == "cancelled"))
                _record_end(state, db, current, "cancelled" if cancelled else "rolled_back", code=error.code)
            elif current["status"] in {"installing", "verifying"} and not (execution and execution.error):
                _record_end(state, db, current, "interrupted_unknown", code="task_interrupted_unknown")
                _forget(state, current)
            elif current.get("cancel_requested") or error and error.code == "cancelled" or record and record["status"] == "cancelled":
                _record_end(state, db, current, "cancelled")
            else:
                code = error.code if error else "install_failed"
                blocked = code in {"permission_changed", "task_interrupted_unknown"}
                _record_end(state, db, current, "blocked" if blocked else "failed", code=code)

    @staticmethod
    def _read_task(state, db, user, task_id):
        task = state.task(db.execute("SELECT * FROM tasks WHERE user=? AND id=?", (user, task_id)).fetchone())
        if not task:
            raise StoreError("store_task_not_found", "市场任务不存在", 404)
        return task

    def public(self, user, task_id=None):
        state = self.state
        with state.db() as db:
            rows = ([self._read_task(state, db, user, task_id)] if task_id else [
                state.task(row) for row in db.execute("""
                    SELECT * FROM tasks WHERE user=? AND json_extract(value,'$.cleared_at') IS NULL
                    ORDER BY seq DESC LIMIT 100
                """, (user,))
            ])
            has_successful_records = not task_id and db.execute("""
                SELECT 1 FROM tasks WHERE user=? AND status='succeeded'
                AND json_extract(value,'$.cleared_at') IS NULL LIMIT 1
            """, (user,)).fetchone() is not None
            positions = {row["id"]: i for i, row in enumerate(self._turns(db), 1)}
            active = bool(positions) or db.execute(
                "SELECT 1 FROM tasks WHERE status IN ('preparing','installing','verifying','deploying') LIMIT 1"
            ).fetchone() is not None
        ledger = TaskLedger(state.root, user)
        result = []
        for row in rows:
            public = {k: v for k, v in row.items() if k in _PUBLIC and v is not None}
            aid = row["agent_task_id"]
            rec = ledger.get(aid, SOURCE, row["session_id"]) if aid and ledger.path.exists() else None
            if rec:
                public.update(execution_status=rec["status"], execution_live=bool(rec.get("execution_live")))
                if rec.get("execution_live") and (tool := (rec.get("progress") or {}).get("tool_name")):
                    public["active_tool"] = tool
            if row.get("setup_evidence"):
                public["setup_evidence"] = {k: row["setup_evidence"][k] for k in ("exit_code", "checked_at", "version")}
            if row.get("cancel_requested") and row["status"] in ACTIVE:
                public["status"] = "cancelling"
            if not row.get("committed") and row["status"] != "succeeded":
                public.pop("restart_required", None)
            if row["status"] == "queued":
                public["queue_position"] = positions[row["store_task_id"]]
            scheduler = find_agent_scheduler(state.root, user) if aid else None
            local = bool(scheduler and scheduler.has_local_task(aid, source=SOURCE, session_id=row["session_id"]))
            public["can_cancel"] = row["status"] == "queued" or (
                row["status"] in ACTIVE and not row.get("cancel_requested") and (not row.get("committed") or row["status"] == "deploying") and (not aid or local)
            )
            mode = _retry_mode(row)
            public["can_retry"] = mode == "retry"
            public["retry_requires_confirmation"] = mode == "confirm"
            public["can_clear"] = row["status"] in TERMINAL and not row.get("cleared_at")
            result.append(public)
        return {"task": result[0]} if task_id else {
            "tasks": result, "queue_active": active, "has_successful_records": has_successful_records,
        }

    def clear_record(self, user, task_id):
        state = self.state
        with state.db(write=True) as db:
            row = self._read_task(state, db, user, task_id)
            if row["status"] not in TERMINAL:
                raise StoreError("task_not_clearable", "任务还未结束，不能清除记录", 409)
            if not row.get("cleared_at"):
                row["cleared_at"] = now()
                state.save_task(db, row)
        return {"ok": True}

    def clear_successful_records(self, user):
        # Keep rows for idempotent submissions, receipts, and restart/failure diagnostics.
        with self.state.db(write=True) as db:
            cursor = db.execute("""
                UPDATE tasks SET value=json_set(value,'$.cleared_at',?)
                WHERE user=? AND status='succeeded' AND json_extract(value,'$.cleared_at') IS NULL
            """, (now(), user))
            return {"ok": True, "cleared": cursor.rowcount}

    def reconfirm_plan(self, user, task_id):
        state = self.state
        with state.db() as db:
            row = self._read_task(state, db, user, task_id)
            if _retry_mode(row) != "confirm":
                raise StoreError("task_not_retryable", "此任务不能重新确认", 409)
            if "binding_scope" not in row:
                raise StoreError("preview_expired", "旧版任务请从能力市场重新预览", 409)
            installer.check_plan(state, db, user, row)
            binding = bindings.get(db, user, binding_id=row["binding_id"]) if row.get("binding_id") else None
        return row, binding

    def cancel(self, user, task_id):
        state = self.state
        scheduler = find_agent_scheduler(state.root, user)
        with state.db(write=True) as db:
            row = self._read_task(state, db, user, task_id)
            if row["status"] == "queued":
                if row.get("committed"):
                    row["cancel_requested"] = True
                    deployment.finish(state, db, row)
                    return {"ok": True, "status": row["status"]}
                _record_end(state, db, row, "cancelled")
                return {"ok": True, "status": "cancelled"}
            if row["status"] not in ACTIVE or (row.get("committed") and (row["status"] != "deploying" or row.get("setup_result"))):
                raise StoreError("task_not_cancellable", "任务已退出或安装记录已提交", 409)
            aid, sid = row["agent_task_id"], row["session_id"]
            if aid and scheduler is None:
                raise StoreError("task_not_cancellable", "执行句柄不在当前进程", 409)
            row["cancel_requested"] = True
            state.save_task(db, row)
        if aid and scheduler:
            try:
                requested = scheduler.cancel(aid, source=SOURCE, session_id=sid)
            except AgentQueueError:
                requested = False
            if not requested:
                raise StoreError("task_not_cancellable", "执行句柄已退出，请刷新状态", 409)
        return {"ok": True, "status": "cancelling"}

    def retry(self, user, task_id):
        state = self.state
        new = "store-task-" + uuid4().hex
        with bindings.gate(state), state.db(write=True) as db:
            old = self._read_task(state, db, user, task_id)
            mode = _retry_mode(old)
            if mode == "confirm":
                raise StoreError("task_not_retryable", "带问卷的任务请重新预览并确认", 409)
            if mode != "retry":
                raise StoreError("task_not_retryable", "只能重试未执行或已回滚的任务", 409)
            if "binding_scope" not in old:
                raise StoreError("preview_expired", "旧版任务请从能力市场重新预览", 409)
            definition, _ = _definition(state.root, user, old["agent_name"])
            if fingerprint(definition) != old["agent_digest"]:
                raise StoreError("permission_changed", "安装代理定义变化，请重新预览", 409)
            self._check_origin(db, user, old)
            installer.check_plan(state, db, user, old)
            self._capacity(db)
            excluded = {"status", "store_task_id", "user", "agent_task_id", "error_code", "can_retry",
                        "cancel_requested", "started_at", "completed_at", "committed", "receipt", "cleared_at"}
            data = {k: v for k, v in old.items() if k not in excluded}
            data["created_at"] = now()
            db.execute("INSERT INTO tasks (id,user,request,status,value) VALUES (?,?,?,'queued',?)",
                       (new, user, "retry:" + new, dumps(data)))
            old["can_retry"] = False
            state.save_task(db, old)
        self.notify()
        return {"ok": True, "store_task_id": new}

    def restart_required(self, user):
        with self.state.db() as db:
            row = db.execute("""
                SELECT value FROM tasks WHERE user=? AND (status='succeeded' OR json_extract(value,'$.committed')=1)
                AND json_extract(value,'$.restart_required')=1 ORDER BY seq DESC LIMIT 1
            """, (user,)).fetchone()
        if not row:
            return False
        data = json.loads(row["value"])
        changed = data.get("installed_at") or data.get("completed_at")
        return bool(changed and datetime.fromisoformat(changed).timestamp() >= self.started)

    def binding_restart_required(self, binding):
        changed = binding.get("restart_changed_at") or binding.get("updated_at")
        return bool(binding["restart_required"] and changed and datetime.fromisoformat(changed).timestamp() >= self.started)

    def stats(self, user):
        state = self.state
        result = {"succeeded": 0, "failed": 0, "cancelled": 0, "updates": 0, "queue_peak": 0}
        duration, measured = 0., 0
        with state.db() as db:
            peak = db.execute("SELECT value FROM metrics WHERE name='queue_peak'").fetchone()
            result["queue_peak"] = int(peak[0]) if peak else 0
            for row in db.execute("SELECT * FROM tasks WHERE user=?", (user,)):
                task = state.task(row)
                if not task.get("completed_at"):
                    continue
                status = task["status"] if task["status"] in {"succeeded", "cancelled"} else "failed"
                if task["status"] == "installed_setup_cancelled":
                    status = "cancelled"
                result[status] += 1
                if status == "succeeded" and task["action"] == "update":
                    result["updates"] += 1
                if task.get("started_at"):
                    duration += (datetime.fromisoformat(task["completed_at"])
                                 - datetime.fromisoformat(task["started_at"])).total_seconds()
                    measured += 1
        return {**result, "average_duration_seconds": max(0, duration / measured) if measured else 0}
