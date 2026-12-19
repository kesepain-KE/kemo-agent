"""The Web market prepares reviews; the queue applies only confirmed plans."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from packaging.version import Version

from . import bindings, installer, references
from .catalog import Catalog
from .inventory import external_rows
from .contracts import StoreError, compatible, digest, dumps
from .packages import cached_package, download, project_payload, read_method, read_payload, remember
from .queue import Queue
from .state import State

_EMPTY_SCHEMA = {"type": "object", "required": [], "properties": {}}


def questionnaire_digest(payload):
    return digest(dumps([payload.normal, payload.secret, payload.config, sorted(payload.manifest.permissions),
                         sorted(payload.manifest.network_domains)]).encode())


def _source_scope(metadata, source_id, scope, action, binding, binding_scope=None):
    data = {**metadata, "source_id": source_id, "install_scope": scope, "action": action,
            "binding_scope": binding["binding_scope"] if binding else binding_scope or "user"}
    if binding:
        data.update(binding_id=binding["id"], binding_revision=binding["revision"],
                    previous_components=binding["components"], from_version=binding["version"])
    if action != "uninstall":
        data["to_version"] = metadata["version"]
    return data


class Market:
    def __init__(self, root: Path):
        self.state = State(root)
        self.catalog = Catalog(self.state)
        self.queue = Queue(self.state, self.catalog)

    def _preview(self, user, plan):
        with bindings.gate(self.state), self.state.db() as db:
            installer.check_plan(self.state, db, user, plan)
        token = uuid4().hex
        expires = self.state.save_preview(user, token, plan)
        keys = {"setup", "action", "name", "version", "install_scope", "binding_scope", "targets", "permissions", "network_domains",
                "dependencies", "restart_required", "changes", "questions_schema", "secret_questions_schema", "package_sha256"}
        return {**{k: v for k, v in plan.items() if k in keys}, "preview_id": token,
                "expires_at": expires, "can_remove_data": False}

    def _preview_payload(self, user, source, raw, scope, *, entry=None, action="install", binding=None,
                         binding_scope=None, retry_from=None):
        payload, scope = read_payload(self.state, raw, user=user, version=self.catalog.version, scope=scope, entry=entry)
        plan = _source_scope(payload.metadata(user), source, scope, action, binding, binding_scope)
        plan["questionnaire_digest"] = questionnaire_digest(payload)
        if plan["binding_scope"] != "user" and "message_route" in plan["kinds"]:
            raise StoreError("unsupported_scope", "绑定到指定档案的消息路由不能共享", 409)
        if plan.get("setup") and plan["binding_scope"] != "user":
            raise StoreError("unsupported_scope", "外部部署仅支持当前档案绑定", 409)
        users = [user]
        if binding and action != "materialize":
            users = sorted(set(binding["initialized_users"]) | {user})
            if action == "update" and len(users) > 1 and binding["questionnaire_digest"] != plan["questionnaire_digest"]:
                raise StoreError("configuration_conflict", "已初始化其他档案，本次更新改变了问卷或权限，不能代为确认", 409)
        projected = project_payload(payload, user, users, materialize=action == "materialize")
        plan["components"] = projected.components
        plan["materialization_users"] = users
        plan["needs_user_setup"] = bool(payload.config or any(item["scope"] == "user" for item in payload.components))
        if action == "materialize":
            plan["targets"] = projected.metadata(user)["targets"]
        changes = []
        if retry_from:
            plan["retry_from"] = retry_from
            changes.append("不会复用上次的问卷答案。")
        elif entry is None and action == "install":
            changes.append("本地 ZIP 由你选择，SHA-256 仅用于核对这次确认的文件。")
        if binding:
            if action == "update":
                changes.append(f"版本：{binding['version']} → {plan['version']}")
            if binding["questionnaire_digest"] != plan["questionnaire_digest"]:
                changes.append("问卷、声明权限、网络域或写入目标有变更，请重新核对。")
            old_targets = {item["target"] for item in bindings.for_user(binding, user)}
            new_targets = {item["target"] for item in plan["components"]}
            if action != "materialize":
                changes.extend(f"解除不再使用的组件：{path}" for path in sorted(old_targets - new_targets))
            installed_files = {item["target"]: set(item["files"]) for item in binding["components"]}
            obsolete = sum(len(installed_files.get(item["target"], set()) - set(item["files"])) for item in plan["components"])
            if obsolete:
                changes.append(f"同时移除保留组件中的 {obsolete} 个旧版登记文件。")
            if action != "materialize" and len(users) > 1:
                changes.append(f"同时维护已初始化的 {len(users)} 个档案的组件；其他档案的答案与密钥不会写入。")
        if any(item["scope"] != "user" for item in plan["components"]):
            changes.append("共享或全局组件使用框架原有发现和权限规则，包绑定范围不隔离组件。")
        if plan["binding_scope"] != "user" and plan["needs_user_setup"]:
            changes.append("其他档案需自行确认并初始化所需的用户层组件或配置。")
        changes.append("组件可能包含可执行代码；市场不执行安装钩子，运行时权限由对应模块管理。")
        plan["changes"] = changes
        remember(self.state, raw, payload.checksum)
        return self._preview(user, plan)

    def preview_package(self, user, source, package, version, scope, binding_scope="user"):
        origin, entry = self.catalog.get_entry(user, source, package, version=version)
        if entry.get("method"):
            raise StoreError("method_read_only", "方法文档只能在能力市场查看，不会安装或执行", 409)
        with self.state.db() as db:
            bindings.release(db, source, package, version, entry["sha256"])
        raw = download(self.state, entry, source_url=origin["url"])
        return self._preview_payload(user, source, raw, scope, entry=entry, binding_scope=binding_scope)

    def preview_method(self, user, source, package, version):
        origin, entry = self.catalog.get_entry(user, source, package, version=version)
        if not entry.get("method"):
            raise StoreError("method_not_found", "该版本没有方法文档", 404)
        raw = download(self.state, entry, source_url=origin["url"])
        return read_method(raw, entry)

    def preview_local(self, user, raw, binding_scope="user"):
        return self._preview_payload(user, "local", raw, None, binding_scope=binding_scope)

    def preview_retry(self, user, task_id):
        row, binding = self.queue.reconfirm_plan(user, task_id)
        entry = None
        if row["source_id"] != "local" and row["action"] in {"install", "update"}:
            _, entry = self.catalog.get_entry(user, row["source_id"], row["package_id"], version=row["version"])
            if entry["sha256"] != row["package_sha256"]:
                raise StoreError("permission_changed", "来源或包摘要已变化，请从能力市场重新预览", 409)
        raw = cached_package(self.state, row["package_sha256"])
        return self._preview_payload(user, row["source_id"], raw, row["install_scope"], entry=entry,
                                     action=row["action"], binding=binding, binding_scope=row["binding_scope"], retry_from=task_id)

    def preview_materialization(self, user, binding_id):
        with self.state.db() as db:
            binding = bindings.get(db, user, binding_id=binding_id)
        if not bindings.live(binding) or binding["binding_scope"] == "user":
            raise StoreError("binding_not_found", "未找到可初始化的绑定", 404)
        if not binding["needs_user_setup"] or user in binding["initialized_users"]:
            raise StoreError("materialization_not_needed", "该档案无需初始化", 409)
        return self._preview_payload(user, binding["source_id"], cached_package(self.state, binding["package_sha256"]),
                                     binding["install_scope"], action="materialize", binding=binding)

    def preview_binding(self, user, binding_id, action):
        with self.state.db() as db:
            binding = bindings.get(db, user, binding_id=binding_id, manage=True)
        if not binding or binding["status"] == "uninstalled":
            raise StoreError("binding_not_found", "安装记录不存在", 404)
        if action == "uninstall":
            # Exact registered files are removed; additional files, input data, and config stay.
            metadata = {k: binding[k] for k in ("package_id", "name", "version", "kinds", "permissions", "network_domains",
                                                 "dependencies", "package_sha256")}
            metadata.update(components=[], targets=[item["target"] + "/" + name for item in bindings.for_user(binding, user)
                                                    for name in sorted(item["files"])][:100],
                            restart_required=binding["restart_required"], questions_schema=_EMPTY_SCHEMA,
                            secret_questions_schema=_EMPTY_SCHEMA,
                            changes=["解除此绑定；仅最后一个归属解除时移除受管组件文件，保留配置和运行数据。"])
            if sum(len(item["files"]) for item in binding["components"]) > 100:
                metadata["changes"].append("文件影响清单仅显示前 100 项。")
            return self._preview(user, _source_scope(metadata, binding["source_id"], binding["install_scope"], action, binding))
        if action == "repair":
            if installer.inventory(self.state.root, binding)[0]:
                raise StoreError("target_conflict", "登记文件与库存一致，无需修复", 409)
            return self._preview_payload(user, binding["source_id"], cached_package(self.state, binding["package_sha256"]),
                                         binding["install_scope"], action=action, binding=binding)
        origin, entry = self.catalog.get_entry(user, binding["source_id"], binding["package_id"], installable=True)
        if Version(entry["version"]) <= Version(binding["version"]):
            raise StoreError("package_not_found", "当前来源没有兼容的更新版本", 404)
        raw = download(self.state, entry, source_url=origin["url"])
        return self._preview_payload(user, binding["source_id"], raw, binding["install_scope"],
                                     entry=entry, action=action, binding=binding)

    def _bindings(self, user):
        with self.state.db() as db:
            rows = bindings.visible(db, user)
            sources = {row["id"]: row for row in self.catalog._sources(db, user)}
        return rows, sources

    def installations(self, user):
        rows_in, origins = self._bindings(user)
        current = self.catalog.version
        rows = []
        managed = {component["target"].casefold() for item in rows_in for component in item["components"]}
        managed.update(path.casefold() for item in rows_in for path in item.get("retained_targets", []))
        with self.state.db() as db:
            states = {row["id"]: references.describe(self, db, user, row, version=current)
                      for row in rows_in if bindings.live(row)}
        for item in rows_in:
            if item["status"] == "uninstalled":
                continue
            public = {key: item[key] for key in (
                "id", "source_id", "package_id", "name", "version", "install_scope", "status",
                "installed_at", "ownership", "kinds", "binding_scope", "bound_user", "revision",
            )}
            reference_state = states[item["id"]]
            public.update(can_manage=item["user"] == user, component_count=len(bindings.for_user(item, user)),
                          needs_materialization=item["needs_user_setup"] and user not in item["initialized_users"],
                          reference_status=reference_state["status"], unavailable_reason=reference_state["unavailable_reason"],
                          restart_required=self.queue.binding_restart_required(item))
            if public["can_manage"]:
                public["last_task_id"] = item["last_task_id"]
                if item.get("setup"):
                    with self.state.db() as db:
                        task = self.queue._read_task(self.state, db, user, item["last_task_id"])
                    public.update(setup=item["setup"], setup_status=task.get("setup_status"),
                                  runtime_status=task.get("runtime_status"), setup_stage=task.get("setup_stage"),
                                  setup_attempt=task.get("setup_attempt", 0),
                                  can_setup=task["status"] in ("installed_setup_failed", "installed_setup_unknown",
                                                               "installed_setup_cancelled", "succeeded"))
            valid, enabled = installer.inventory(self.state.root, item, user=user)
            if not valid:
                public["status"] = "broken"
            if enabled is not None and set(item["kinds"]) <= {"agent"}:
                public["enabled"] = enabled
            origin = origins.get(item["source_id"])
            if item["source_id"] != "local":
                public["source_state"] = self.catalog.source_package_state(origin, item["package_id"])
            if origin:
                public["source_name"] = origin["name"]
            if public["can_manage"] and origin and origin["enabled"] and origin["status"] == "ready":
                candidates = self.catalog.candidates(origin, item["package_id"], available_only=True)
                version = self.catalog.best([row for row in candidates if not row.get("method")], current)
                if version and compatible(version, current) and Version(version["version"]) > Version(item["version"]):
                    public["available_version"] = version["version"]
            rows.append(public)
        return {"installations": rows + external_rows(self.state.root, user, managed),
                "restart_required": any(row["restart_required"] for row in rows) or self.queue.restart_required(user)}

    def diagnostics(self, user):
        rows, sources = self._bindings(user)
        result = []
        for origin in sources.values():
            if origin["enabled"]:
                row = self.catalog.public_source(origin)
                result.append({"name": row["name"], "status": row["status"],
                               "detail": row.get("last_error") or (
                                   "发布索引中有部分来源或能力暂不可用。" if row["partial"] else "")})
        for item in rows:
            if item["status"] != "uninstalled":
                valid, _ = installer.inventory(self.state.root, item, user=user)
                try:
                    cached_package(self.state, item["package_sha256"])
                    cached = True
                except StoreError:
                    cached = False
                result.append({"name": item["name"], "status": "ready" if valid and cached else "error",
                               "detail": ("安装清单与实测文件一致" if valid else "登记文件缺失或发生改变")
                               + ("；暂存摘要匹配" if cached else "；安装包缓存不可用")})
        with self.state.db() as db:
            schema = db.execute("SELECT value FROM metrics WHERE name='package_schema'").fetchone()[0]
            result.append({"name": "绑定存储", "status": "ready", "detail": f"迁移版本 {schema}"})
            for origin in sources.values():
                for entry in origin["entries"]:
                    try:
                        bindings.release(db, origin["id"], entry["id"], entry["version"], entry["sha256"])
                    except StoreError:
                        result.append({"name": entry["name"], "status": "release_conflict",
                                       "detail": f"{origin['name']} · v{entry['version']} · 索引与本机发行摘要不一致"})
            for item in rows:
                if bindings.live(item):
                    data = references.describe(self, db, user, item)
                    if not data["referenceable"]:
                        result.append({"name": item["name"], "status": data["status"], "detail": data["unavailable_reason"]})
            own = {item["id"]: item["name"] for item in rows if bindings.live(item)}
            for row in db.execute("SELECT * FROM package_references WHERE released_at IS NULL ORDER BY rowid DESC"):
                if row["binding"] not in own:
                    continue
                state = references.execution_state(self.state, row)
                if state != "exited":
                    result.append({"name": own[row["binding"]], "status": "occupied" if state == "active" else "exit_unconfirmed",
                                   "detail": row["run"] if row["user"] == user else "其他档案仍有未确认退出的运行"})
            for row in db.execute("""SELECT * FROM tasks WHERE user=? AND (
                status IN ('interrupted_unknown','rollback_failed','blocked','installed_setup_unknown','installed_setup_failed') OR
                json_extract(value, '$.error_code') IN ('release_conflict','resource_conflict','resource_occupied','configuration_conflict'))
                ORDER BY seq DESC LIMIT 20""",
                                  (user,)):
                task = self.state.task(row)
                if task is not None:
                    result.append({"name": task["name"], "status": task["status"],
                                   "detail": f"{task['store_task_id']} · {task.get('error_code', '')}",
                                   "suggestion": "核对组件和事务备份，不自动重放。"})
        settings = self.queue.settings(user)
        agent = next((a for a in settings["agents"] if a["name"] == settings["agent_name"]), None)
        result.append({"name": settings["agent_name"], "status": "ready" if agent and agent["eligible"] else "error",
                       "detail": agent["reason"] if agent else "未发现所选代理"})
        return {"checks": result}
