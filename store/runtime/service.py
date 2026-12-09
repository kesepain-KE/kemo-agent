"""The Web market prepares reviews; the queue applies only confirmed plans."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from packaging.version import Version

from . import installer
from .catalog import Catalog
from .inventory import external_rows
from .contracts import StoreError, compatible, digest, dumps
from .packages import cached_package, download, read_method, read_payload, remember
from .queue import Queue
from .state import State

_EMPTY_SCHEMA = {"type": "object", "required": [], "properties": {}}


def questionnaire_digest(payload):
    return digest(dumps([payload.normal, payload.secret, payload.config, sorted(payload.manifest.permissions),
                         sorted(payload.manifest.network_domains)]).encode())


def _source_scope(metadata, source_id, scope, action, binding):
    data = {**metadata, "source_id": source_id, "install_scope": scope, "action": action}
    if binding:
        data.update(binding_id=binding["id"], binding_revision=binding["last_task_id"],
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
        with self.state.db() as db:
            installer.check_plan(self.state, db, user, plan)
        token = uuid4().hex
        expires = self.state.save_preview(user, token, plan)
        keys = {"action", "name", "version", "install_scope", "targets", "permissions", "network_domains",
                "dependencies", "restart_required", "changes", "questions_schema", "secret_questions_schema", "package_sha256"}
        return {**{k: v for k, v in plan.items() if k in keys}, "preview_id": token,
                "expires_at": expires, "can_remove_data": False}

    def _preview_payload(self, user, source, raw, scope, *, entry=None, action="install", binding=None, retry_from=None):
        payload, scope = read_payload(self.state, raw, user=user, version=self.catalog.version, scope=scope, entry=entry)
        plan = _source_scope(payload.metadata(user), source, scope, action, binding)
        plan["questionnaire_digest"] = questionnaire_digest(payload)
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
            old_targets = {item["target"] for item in binding["components"]}
            new_targets = {item["target"] for item in plan["components"]}
            changes.extend(f"移除原组件文件：{path}" for path in sorted(old_targets - new_targets))
            installed_files = {item["target"]: set(item["files"]) for item in binding["components"]}
            obsolete = sum(len(installed_files.get(item["target"], set()) - set(item["files"])) for item in plan["components"])
            if obsolete:
                changes.append(f"同时移除保留组件中的 {obsolete} 个旧版登记文件。")
        changes.append("组件可能包含可执行代码；市场不执行安装钩子，运行时权限由对应模块管理。")
        plan["changes"] = changes
        remember(self.state, raw, payload.checksum)
        return self._preview(user, plan)

    def preview_package(self, user, source, package, version, scope):
        origin, entry = self.catalog.get_entry(user, source, package, version=version)
        if entry.get("method"):
            raise StoreError("method_read_only", "方法文档只能在能力市场查看，不会安装或执行", 409)
        raw = download(self.state, entry, source_url=origin["url"])
        return self._preview_payload(user, source, raw, scope, entry=entry)

    def preview_method(self, user, source, package, version):
        origin, entry = self.catalog.get_entry(user, source, package, version=version)
        if not entry.get("method"):
            raise StoreError("method_not_found", "该版本没有方法文档", 404)
        raw = download(self.state, entry, source_url=origin["url"])
        return read_method(raw, entry)

    def preview_local(self, user, raw):
        return self._preview_payload(user, "local", raw, None)

    def preview_retry(self, user, task_id):
        row, binding = self.queue.reconfirm_plan(user, task_id)
        entry = None
        if row["source_id"] != "local" and row["action"] in {"install", "update"}:
            _, entry = self.catalog.get_entry(user, row["source_id"], row["package_id"], version=row["version"])
            if entry["sha256"] != row["package_sha256"]:
                raise StoreError("permission_changed", "来源或包摘要已变化，请从能力市场重新预览", 409)
        raw = cached_package(self.state, row["package_sha256"])
        return self._preview_payload(user, row["source_id"], raw, row["install_scope"], entry=entry,
                                     action=row["action"], binding=binding, retry_from=task_id)

    def preview_binding(self, user, binding_id, action):
        with self.state.db() as db:
            binding = self.state.binding(db, user, binding_id=binding_id)
        if not binding or binding["status"] == "uninstalled":
            raise StoreError("binding_not_found", "安装记录不存在", 404)
        if action == "uninstall":
            # Exact registered files are removed; additional files, input data, and config stay.
            metadata = {k: binding[k] for k in ("package_id", "name", "version", "kinds", "permissions", "network_domains",
                                                 "dependencies", "package_sha256")}
            metadata.update(components=[], targets=[item["target"] + "/" + name for item in binding["components"]
                                                    for name in sorted(item["files"])][:100],
                            restart_required=binding["restart_required"], questions_schema=_EMPTY_SCHEMA,
                            secret_questions_schema=_EMPTY_SCHEMA,
                            changes=["只移除登记且校验归属的组件文件，保留配置和运行数据。"])
            if sum(len(item["files"]) for item in binding["components"]) > 100:
                metadata["changes"].append("文件影响清单仅显示前 100 项。")
            return self._preview(user, _source_scope(metadata, binding["source_id"], binding["install_scope"], action, binding))
        if action == "repair":
            if installer.inventory(self.state.root, binding)[0]:
                raise StoreError("target_conflict", "登记文件与库存一致，无需修复", 409)
            return self._preview_payload(user, binding["source_id"], cached_package(self.state, binding["package_sha256"]),
                                         binding["install_scope"], action=action, binding=binding)
        if "message_route" in binding["kinds"]:
            raise StoreError("unsupported_scope", "消息路由的就地升级暂不支持")
        origin, entry = self.catalog.get_entry(user, binding["source_id"], binding["package_id"], installable=True)
        if Version(entry["version"]) <= Version(binding["version"]):
            raise StoreError("package_not_found", "当前来源没有兼容的更新版本", 404)
        raw = download(self.state, entry, source_url=origin["url"])
        return self._preview_payload(user, binding["source_id"], raw, binding["install_scope"],
                                     entry=entry, action=action, binding=binding)

    def _bindings(self, user):
        with self.state.db() as db:
            bindings = list(self.catalog._inventory(db, user).values())
            sources = {row["id"]: row for row in self.catalog._sources(db, user)}
        return bindings, sources

    def installations(self, user):
        bindings, origins = self._bindings(user)
        rows = []
        managed = {component["target"].casefold() for item in bindings for component in item["components"]}
        managed.update(path.casefold() for item in bindings for path in item.get("retained_targets", []))
        for item in bindings:
            if item["status"] == "uninstalled":
                continue
            public = {key: item[key] for key in (
                "id", "source_id", "package_id", "name", "version", "install_scope", "status",
                "installed_at", "last_task_id", "ownership", "kinds", "restart_required",
            )}
            valid, enabled = installer.inventory(self.state.root, item)
            if not valid:
                public["status"] = "broken"
            if enabled is not None and set(item["kinds"]) <= {"agent"}:
                public["enabled"] = enabled
            origin = origins.get(item["source_id"])
            if origin:
                public["source_name"] = origin["name"]
            if origin and origin["enabled"] and origin["status"] == "ready" and "message_route" not in item["kinds"]:
                version = self.catalog.best([row for row in self.catalog.candidates(origin, item["package_id"]) if not row.get("method")])
                if version and compatible(version, self.catalog.version) and Version(version["version"]) > Version(item["version"]):
                    public["available_version"] = version["version"]
            rows.append(public)
        return {"installations": rows + external_rows(self.state.root, user, managed),
                "restart_required": self.queue.restart_required(user)}

    def diagnostics(self, user):
        bindings, sources = self._bindings(user)
        result = [{"name": origin["name"], "status": origin["status"], "detail": origin.get("last_error", "")}
                  for origin in sources.values() if origin["enabled"]]
        for item in bindings:
            if item["status"] != "uninstalled":
                valid, _ = installer.inventory(self.state.root, item)
                try:
                    cached_package(self.state, item["package_sha256"])
                    cached = True
                except StoreError:
                    cached = False
                result.append({"name": item["name"], "status": "ready" if valid and cached else "error",
                               "detail": ("安装清单与实测文件一致" if valid else "登记文件缺失或发生改变")
                               + ("；暂存摘要匹配" if cached else "；安装包缓存不可用")})
        with self.state.db() as db:
            for row in db.execute("SELECT * FROM tasks WHERE user=? AND status IN ('interrupted_unknown','rollback_failed','blocked') ORDER BY seq DESC LIMIT 20",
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
