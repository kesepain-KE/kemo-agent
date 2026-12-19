"""A committed installation gets a separate, explicitly authorized scheduler turn."""
from __future__ import annotations

import json
import os
import shlex
import sys
from dataclasses import replace
from pathlib import Path

from agents._runtime.resources import AgentCapabilityError, build_agent_tool_registry
from run.tools import ToolError
from . import bindings, installer
from .contracts import StoreError, digest, dumps, now
from .state import State, guarded

HEALTH_SHELL = "powershell" if os.name == "nt" else "sh"
TOOLS = ("store_manage", "file", "shell", "network", "expand_call", "wait_for_condition", "get_current_time")
STAGES = ("environment", "download", "verify", "extract", "build", "configure", "start", "healthcheck")
OUTCOMES = {"failed": "installed_setup_failed", "unknown": "installed_setup_unknown",
            "cancelled": "installed_setup_cancelled", "deployed": "succeeded"}
SETTING = "enhanced_installer_enabled"


def enabled(db):
    return bool(db.execute("SELECT 1 FROM metrics WHERE name=? AND value='1'", (SETTING,)).fetchone())


def profile(definition):
    if definition.source != "builtin" or definition.name != "capability_installer":
        raise StoreError("agent_unavailable", "外部部署只允许内置安装助手", 409)
    instruction = (definition.directory / "DEPLOY.md").read_text("utf-8")
    return replace(definition, instruction=instruction, instruction_file="DEPLOY.md",
                   capabilities=replace(definition.capabilities, plugin_tools=TOOLS,
                                        plugin_permissions=("read", "write", "delete"), max_tool_iterations=160))


def profile_digest(definition):
    return digest(dumps([definition.instruction, TOOLS, definition.capabilities.max_tool_iterations]).encode())


def authorize(db, root, user, definition, config):
    if not enabled(db):
        raise StoreError("setup_disabled", "请先在能力市场高级设置开启增强部署", 409)
    try:
        target = profile(definition)
        if set(build_agent_tool_registry(root, user, target, config).tools) == set(TOOLS):
            return profile_digest(target)
    except (AgentCapabilityError, ToolError, OSError):
        pass
    raise StoreError("agent_unavailable", "部署工具不可用，请检查文件删除、读写权限及插件开关", 409)


def runtime_profile(root, user, definition, source, sid, aid):
    state = State(Path(root))
    row = state.bound(user, aid, source, sid)
    if not row or row["agent_name"] != definition.name or row["status"] not in ("preparing", "deploying"):
        raise StoreError("agent_unavailable", "当前执行没有可用的市场任务", 409)
    if row["status"] != "deploying":
        return definition, {"store_manage"}
    target = profile(definition)
    with state.db() as db:
        if (not enabled(db) or not row.get("committed") or not row.get("setup")
                or row.get("cancel_requested") or row.get("setup_digest") != profile_digest(target)):
            raise StoreError("permission_changed", "部署授权变化，已停止", 409)
    return target, set(TOOLS)


def check_turn(root, user, source, session, task_id):
    state = State(Path(root))
    row = state.bound(user, task_id, source, session)
    with state.db() as db:
        if (not row or row["status"] != "deploying" or not enabled(db)
                or not row.get("guide_checked") or row.get("cancel_requested") or row.get("setup_result")):
            raise StoreError("agent_unavailable", "部署权限已关闭或任务已经收尾", 409)


def check_binding(state, db, task):
    if not installer.recovered_commit(state, db, task):
        raise StoreError("target_conflict", "组件、绑定版本或任务归属已变化，未执行部署", 409)
    binding = bindings.get(db, task["user"], binding_id=task["receipt"]["binding_id"], manage=True)
    if not binding or binding.get("setup") != task["setup"]:
        raise StoreError("target_conflict", "部署合同已变化", 409)
    bindings.check_occupancy(state, db, task["targets"], binding_id=binding["id"])
    return binding


def mirror(db, task):
    # Update only deployment metadata, never rewrite component ownership.
    patch = {key: task[key] for key in ("setup_status", "setup_stage", "runtime_status") if key in task}
    result = db.execute("""UPDATE package_bindings SET value=json_patch(value,?)
        WHERE id=? AND revision=? AND active=1 AND json_extract(value,'$.last_task_id')=?""",
        (dumps(patch), task["receipt"]["binding_id"], task["receipt"]["binding_revision"], task["store_task_id"]))
    if result.rowcount != 1:
        raise StoreError("target_conflict", "部署绑定已过期", 409)


def enqueue(state, db, task):
    if aid := task.get("agent_task_id"):
        task.setdefault("previous_executions", []).append(aid)
    task.update(status="queued", setup_status="pending", runtime_status="unchecked", agent_task_id=None,
                setup_attempt=task.get("setup_attempt", 0) + 1)
    for key in ("completed_at", "cancel_requested", "error_code", "cleared_at", "setup_result", "setup_evidence", "guide_checked"):
        task.pop(key, None)
    db.execute("UPDATE tasks SET agent_task=NULL WHERE id=?", (task["store_task_id"],))
    state.save_task(db, task)
    mirror(db, task)


def finish(state, db, task, *, code=None):
    result = task.get("setup_result") or ("cancelled" if task.get("cancel_requested") else "unknown")
    task.update(status=OUTCOMES[result], setup_status=result, completed_at=now(), can_retry=False)
    if result != "deployed":
        task.pop("setup_evidence", None)
        task["runtime_status"] = "unchecked"
        task["error_code"] = code or "setup_" + result
    state.save_task(db, task)
    try:
        mirror(db, task)
    except StoreError:
        task.update(status="installed_setup_unknown", setup_status="unknown", error_code="target_conflict")
        state.save_task(db, task)


def continue_setup(queue, user, task_id, attempt, reconciled):
    from .queue import _definition, fingerprint
    state = queue.state
    with bindings.gate(state), state.db(write=True) as db:
        task = queue._read_task(state, db, user, task_id)
        if (not task.get("setup") or not task.get("committed") or task["status"] not in OUTCOMES.values()
                or task.get("setup_attempt", 0) != attempt):
            raise StoreError("task_not_retryable", "状态已变化，请刷新后核对", 409)
        if task["setup_status"] in ("unknown", "cancelled") and not reconciled:
            raise StoreError("reconcile_required", "请先对账现有进程、端口及文件", 409)
        definition, config = _definition(state.root, user, task["agent_name"])
        if fingerprint(definition) != task["agent_digest"]:
            raise StoreError("permission_changed", "安装助手已改变，请重新核对", 409)
        queue._check_origin(db, user, task)
        check_binding(state, db, task)
        task["setup_digest"] = authorize(db, state.root, user, definition, config)
        queue._capacity(db)
        task.setdefault("setup_history", []).append({k: task.get(k) for k in (
            "setup_attempt", "setup_stage", "setup_status", "setup_evidence", "completed_at")})
        task["setup_history"] = task["setup_history"][-16:]
        task["previous_executions"] = task.get("previous_executions", [])[-16:]
        enqueue(state, db, task)
    queue.notify()
    return {"store_task_id": task_id}


def inspection(state, task, payload):
    spec = payload.manifest.setup
    for item, files in zip(payload.components, payload.contents, strict=True):
        if item["name"] == spec.component:
            spec.verify(files)
            path = guarded(state.root, item["target"] + "/" + spec.guide)
            if digest(path.read_bytes()) != spec.guide_sha256:
                break
            return {"ok": True, "setup": task["setup"], "guide_path": str(path),
                    "component_root": str(path.parents[len(spec.guide.split("/")) - 1]),
                    "health_command": health_command(state, item), "health_shell": HEALTH_SHELL,
                    "attempt": task["setup_attempt"],
                    "previous_stage": task.get("setup_stage"), "version": task["version"]}
    raise StoreError("manifest_mismatch", "部署指南没有通过核验", 409)


def health_command(state, item):
    path = guarded(state.root, item["target"] + "/scripts/healthcheck.py")
    if os.name == "nt":
        def literal(value):
            return "'" + str(value).replace("'", "''") + "'"
        return f"& {literal(sys.executable)} -I -B {literal(path)}"
    return shlex.join([sys.executable, "-I", "-B", str(path)])


def evidence(state, task, records, ref):
    item = next(c for c in task["components"] if c["name"] == task["setup"]["component"])
    if not records or "scripts/healthcheck.py" not in item["files"]:
        return None
    record = records[-1]
    args = record.get("arguments", {})
    result = record.get("result", {}).get("result") or {}
    if ((ref is not None and ref != record["id"]) or record["name"] != "shell" or record["status"] != "completed"
            or record.get("duplicate") or args.get("command") != health_command(state, item)
            or args.get("action", "run") != "run" or args.get("background") or args.get("pty")
            or not isinstance(result, dict) or result.get("ok") is not True or result.get("exit_code") != 0
            or args.get("env") or args.get("stdin") or result.get("shell_type") != HEALTH_SHELL
            or result.get("timed_out") or result.get("cancelled") or result.get("truncated")):
        return None
    try:
        report = json.loads(result["output"])
    except (KeyError, TypeError, ValueError):
        return None
    if (not isinstance(report, dict) or report.get("ok") is not True
            or report.get("version") != task["version"]
            or report.get("runtime") not in ("ready", "waiting_login")):
        return None
    return {"tool_call_id": record["id"], "exit_code": 0, "runtime": report["runtime"],
            "version": task["version"], "checked_at": now()}


def invoke(execution, action, context, fields):
    state = execution.queue.state
    with state.db(write=True) as db:
        task = execution.queue._read_task(state, db, execution.task["user"], execution.task["store_task_id"])
        if task["agent_task_id"] != context["task_id"] or task["status"] != "deploying":
            raise StoreError("agent_unavailable", "部署执行归属已变化", 409)
        if task.get("setup_result"):
            return {"ok": True, "setup_status": task["setup_result"]}
        if task.get("cancel_requested") or not enabled(db):
            raise StoreError("cancelled", "部署已停止", 409)
        if action == "inspect":
            result = inspection(state, task, execution.payload)
            task["guide_checked"] = True
            state.save_task(db, task)
            return result
        if not task.get("guide_checked"):
            raise StoreError("invalid_request", "请先核验部署指南")
        stage = fields.get("setup_stage")
        if stage not in STAGES or action not in ("setup_progress", "complete_setup"):
            raise StoreError("invalid_request", "部署阶段不能重新安装")
        task["setup_stage"] = stage
        if action == "complete_setup":
            result = fields.get("setup_status")
            if result not in ("failed", "unknown", "deployed"):
                raise StoreError("invalid_request", "需要部署结果")
            if result == "deployed":
                check_binding(state, db, task)
                proof = evidence(state, task, context.get("tool_records"), fields.get("evidence_ref"))
                if stage != "healthcheck" or not proof:
                    raise StoreError("setup_unverified", "缺少本次部署的有效健康检查回执", 409)
                task.update(setup_evidence=proof, runtime_status=proof["runtime"])
            task["setup_result"] = result
        state.save_task(db, task)
    return {"ok": True, "setup_stage": stage, "setup_status": task.get("setup_result", "deploying")}
