"""Resolve installed packages and keep their resources pinned until execution exits."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections import defaultdict
from uuid import uuid4

from run.cards import CardError, IntegrationStore, card_read_connection, session_key
from run.infra import process_identity_matches, process_snapshot

from . import bindings, installer
from .contracts import StoreError, compatible, dumps, now

_UNAVAILABLE = ("reference_binding_unavailable", "指定绑定已失效，请重新选择")


def public_snapshot(snapshot):
    return {key: snapshot[key] for key in ("binding_id", "binding_revision", "source_id", "package_id",
                                           "version", "client_reference_id")}


def tool_still_allowed(root, user, definition, component):
    from run.config import load_config
    from run.tools import ToolRegistry, apply_runtime_tool_policy

    config = load_config(user, root)
    if not (config.get("tools") or {}).get("enabled", True):
        return False
    if not apply_runtime_tool_policy(ToolRegistry({definition.name: definition}), config).tools:
        return False
    try:
        return installer.check_component(root, component, user) is True
    except (StoreError, OSError):
        return False


def describe(market, db, user, binding, *, version=None):
    result = {
        "binding_id": binding["id"], "binding_revision": binding["revision"],
        "source_id": binding["source_id"], "package_id": binding["package_id"],
        "name": binding["name"], "version": binding["version"],
        "binding_scope": binding["binding_scope"], "manifest_digest": binding.get("manifest_digest"),
        "status": "ready", "unavailable_reason": None, "referenceable": True,
        "component_count": len(bindings.for_user(binding, user)), "components": [],
    }

    def unavailable(status, reason):
        return {**result, "status": status, "unavailable_reason": reason, "referenceable": False}

    if not bindings.live(binding):
        return unavailable("stale", "该绑定已卸载")
    if bindings.interrupted(db, binding["source_id"], binding["package_id"],
                            [item["target"] for item in bindings.for_user(binding, user)]):
        return unavailable("conflict", "存在尚未核清的安装事务，请查看诊断")
    if binding["status"] != "installed":
        return unavailable("broken", "安装登记异常，请在已安装页核查")
    if binding.get("setup") and binding.get("setup_status") != "deployed":
        return unavailable("setup_required", "文件已安装，外部部署尚未核验通过")
    if binding.get("runtime_status") == "waiting_login":
        return unavailable("waiting_login", "请先登录外部服务，再在已安装页重新检测")
    if not binding.get("compatibility") or not result["manifest_digest"]:
        return unavailable("stale", "无法核验该安装的原始发行清单")
    if not compatible(binding, market.catalog.version if version is None else version):
        return unavailable("stale", "发行版本不兼容当前框架")
    try:
        registered = bindings.release(db, binding["source_id"], binding["package_id"], binding["version"],
                                      binding["package_sha256"], result["manifest_digest"])
    except StoreError:
        return unavailable("conflict", "发行摘要与登记记录不一致")
    if registered != result["manifest_digest"]:
        return unavailable("broken", "发行清单记录不完整")
    if binding["needs_user_setup"] and user not in binding["initialized_users"]:
        return unavailable("needs_materialization", "此档案尚未初始化")
    components = []
    restart = market.queue.binding_restart_required(binding)
    for item in bindings.for_user(binding, user):
        try:
            enabled = installer.check_component(market.state.root, item, user)
        except (StoreError, OSError):
            return unavailable("broken", "受管组件缺失或已被修改，请查看诊断")
        components.append({
            "component_key": item["kind"] + ":" + item["name"], "kind": item["kind"],
            "name": item["name"], "target": item["target"], "enabled": enabled,
            "integrity": "ready", "runtime_state": "restart_required" if restart else "available_on_disk",
            "restart_required": restart,
        })
    if not components:
        return unavailable("broken", "没有可核对的组件物化")
    result["components"] = components
    return unavailable("restart_required", "组件变更后需要重启服务") if restart else result


def listing(market, user):
    groups = defaultdict(list)
    version = market.catalog.version
    with market.state.db() as db:
        for binding in bindings.ordered(bindings.visible(db, user)):
            if bindings.live(binding):
                item = describe(market, db, user, binding, version=version)
                item.pop("components")
                item.pop("manifest_digest")
                groups[item["source_id"], item["package_id"]].append(item)
    result = []
    for candidates in groups.values():
        default = next((item for item in candidates if item["referenceable"]), None)
        result.append({**(default or candidates[0]), "default_binding_id": default["binding_id"] if default else None,
                       "candidates": candidates})
    return {"packages": result}


def detail(market, user, binding_id):
    with market.state.db() as db:
        binding = bindings.get(db, user, binding_id=binding_id)
        if not binding:
            raise StoreError("reference_not_found", "未找到可见的能力包绑定", 404)
        return describe(market, db, user, binding)


def acquire(market, user, source, session, run, task, intents, *, cancel_event):
    """Check the precise client intent and register all snapshots or none."""
    state = market.state
    integration = f"integration_{uuid4().hex}"
    pid = os.getpid()
    owner = process_snapshot(pid).get("process_started_at", "")
    version = market.catalog.version
    snapshots = []
    with bindings.gate(state, cancel_event=cancel_event), state.db(write=True) as db:
        if db.execute("SELECT 1 FROM package_references WHERE run=? LIMIT 1", (run,)).fetchone():
            raise StoreError("reference_run_conflict", "运行 ID 已登记引用，不可重复发起", 409)
        seen = {}
        for intent in intents:
            binding_id = intent.binding_id
            if binding_id in seen:
                if seen[binding_id] != intent.expected_binding_revision:
                    raise StoreError("reference_version_conflict", "同一绑定的修订不一致，请重新选择", 409)
                continue
            binding = bindings.get(db, user, binding_id=binding_id)
            if not bindings.live(binding):
                raise StoreError(*_UNAVAILABLE, 409)
            if intent.expected_binding_revision != binding["revision"]:
                raise StoreError("reference_version_conflict", "安装绑定已更新，请重新选择后发送", 409)
            item = describe(market, db, user, binding, version=version)
            if not item["referenceable"]:
                raise StoreError(_UNAVAILABLE[0], item["unavailable_reason"], 409)
            snapshot = {key: item[key] for key in ("binding_id", "binding_revision", "source_id", "package_id",
                                                  "name", "version", "manifest_digest", "components")}
            snapshot.update(client_reference_id=intent.client_reference_id, resolution_mode="task_snapshot")
            targets = sorted({component["target"].casefold() for component in item["components"]}
                             | {f"store/data/users/{user}/store_data/{item['package_id']}".casefold()})
            db.execute("""INSERT INTO package_references
                (run,binding,user,source,session,integration,task,owner_pid,owner_started,snapshot,targets,acquired_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", (run, binding_id, user, source, session, integration,
                                                       task, pid, owner, dumps(snapshot), dumps(targets), now()))
            snapshots.append(snapshot)
            seen[binding_id] = binding["revision"]
    return integration, snapshots


def resume(root, user, source, session, run, integration):
    from .state import State

    state = State(root)
    if not (state.directory / "market.sqlite3").is_file():
        return []
    with state.db(write=True) as db:
        snapshots = [json.loads(row[0]) for row in db.execute(
            """SELECT snapshot FROM package_references WHERE user=? AND source=? AND session=? AND run=?
            AND integration=? AND released_at IS NULL ORDER BY rowid""", (user, source, session, run, integration)
        )]
        if snapshots:
            pid = os.getpid()
            db.execute("""UPDATE package_references SET owner_pid=?,owner_started=?,worker_finished=0
                WHERE user=? AND run=? AND integration=? AND released_at IS NULL""",
                       (pid, process_snapshot(pid).get("process_started_at", ""), user, run, integration))
        return snapshots


def engine_started(root, user, run, integration):
    from .state import State

    with State(root).db(write=True) as db:
        changed = db.execute("""UPDATE package_references SET engine_started=1
            WHERE user=? AND run=? AND integration=? AND released_at IS NULL""", (user, run, integration)).rowcount
        if not changed:
            raise StoreError("reference_binding_unavailable", "运行没有有效的能力包占用", 409)


def execution_state(state, row):
    """Return exited only from host, CardStream, agent and Shell evidence."""
    from run.agents import FINAL_TASK_STATUSES, TaskLedger
    from run.tools import ShellInbox

    user, source, session = (row[key] for key in ("user", "source", "session"))
    try:
        if not row["worker_finished"]:
            identity = process_identity_matches(process_snapshot(row["owner_pid"]),
                                                process_started_at=row["owner_started"])
            if identity is not False:
                return "active" if identity else "unknown"
        with card_read_connection(state.root, user) as db:
            integration = db.execute(
                "SELECT * FROM card_integrations WHERE integration_id=? AND session_key=?",
                (row["integration"], session_key(source, session)),
            ).fetchone() if db is not None else None
            if integration is not None and db is not None:
                if not integration["response_closed"] and (
                    (not IntegrationStore._owner_lost(integration))
                    or IntegrationStore._decision_resumable(db, integration)
                ):
                    return "active"
                if db.execute(
                    "SELECT 1 FROM card_tool_executions WHERE integration_id=? AND execution_live=1 LIMIT 1",
                    (row["integration"],),
                ).fetchone():
                    return "active"
            elif row["engine_started"]:
                return "unknown"
        ledger = TaskLedger(state.root, user)
        child_ids = set()
        if ledger.path.is_file():
            with ledger.db(read_only=True) as db:
                children = db.execute(
                    "SELECT record FROM agent_tasks WHERE source=? AND session=? AND parent=?",
                    (source, session, row["task"]),
                ).fetchall()
            for entry in children:
                child = ledger.reconcile(ledger.decode(entry))
                if child.get("execution_live") or child["status"] not in FINAL_TASK_STATUSES:
                    return "active"
                child_ids.add(child["id"])
        if ShellInbox(state.root, user, source, session, root_task_id=row["task"]).has_live_execution(
            owned_task_ids=child_ids
        ):
            return "active"
        return "exited"
    except (OSError, CardError, ValueError, RuntimeError, sqlite3.Error):
        logging.getLogger(__name__).exception("无法核对能力包占用的退出证据：%s", row["run"])
        return "unknown"


def worker_finished(state, user, run):
    with state.db(write=True) as db:
        db.execute("UPDATE package_references SET worker_finished=1 WHERE run=? AND user=?", (run, user))
        release_exited(state, db, run=run)


def release_exited(state, db, *, run=None):
    sql = "SELECT * FROM package_references WHERE released_at IS NULL"
    rows = db.execute(sql + " AND run=?" if run else sql, (run,) if run else ()).fetchall()
    by_run = {row["run"]: row for row in rows}
    for ident, row in by_run.items():
        if execution_state(state, row) == "exited":
            db.execute("UPDATE package_references SET released_at=? WHERE run=? AND released_at IS NULL",
                       (now(), ident))
