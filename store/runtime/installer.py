"""One deterministic transaction for install, update and uninstall."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import ExitStack
from pathlib import Path

import yaml
from run.extensions import ModuleRuntimeCancelled, ModuleRuntimeError, module_execution_lock
from web.services._io import atomic_write

from . import bindings
from .contracts import StoreError, digest, dumps, now
from .packages import EXPANDED_MAX, component_static, managed_digest
from .state import check_private, guarded, private_directory, write_secret

_MAX_CONFIG = 1024 * 1024
_ANCHOR = {"agent.json", "module.yaml", "message.json", "plugin.yaml", "SKILL.md"}


def _read_bytes(path, max_bytes=EXPANDED_MAX):
    if not path.exists():
        return None
    if not path.is_file():
        raise StoreError("target_conflict", "目标不是可校验的普通文件", 409)
    with path.open("rb") as file:
        raw = file.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise StoreError("target_conflict", "目标超过市场校验大小限制", 409)
    return raw


def _checksum(path, *, module_manifest=False):
    return managed_digest(_read_bytes(path), module_manifest=module_manifest)


def _case_conflict(root, relative):
    if os.name == "nt":
        return
    path = root
    for part in relative.split("/"):
        if path.is_dir() and any(child.name.casefold() == part.casefold() and child.name != part for child in path.iterdir()):
            raise StoreError("target_conflict", "目标与现存目录或文件仅大小写不同", 409)
        path = path / part


def _check_file(root, item, name, wanted, *, allow_missing=False):
    path = guarded(root, item["target"] + "/" + name)
    raw = _read_bytes(path)
    actual = managed_digest(raw, module_manifest=item["kind"] in {"sense", "expand"} and name == "module.yaml")
    if actual != wanted and (actual is not None or not allow_missing):
        raise StoreError("target_conflict", f"已登记的文件有变动：{item['target']}/{name}", 409)
    return raw


def _check_bindings(state, db, user, plan):
    action, source, package = (plan[k] for k in ("action", "source_id", "package_id"))
    if action == "install":
        current = bindings.get(db, user, source=source, package=package, scope=plan["binding_scope"])
    else:
        current = bindings.get(db, user, binding_id=plan["binding_id"], manage=action != "materialize")
    components = plan["components"] + plan.get("previous_components", [])
    if bindings.interrupted(db, source, package, [item["target"] for item in components]):
        raise StoreError("task_interrupted_unknown", "此能力有未核清副作用的事务，请先检查诊断与备份", 409, effects="unknown")
    if action == "install":
        if bindings.live(current):
            raise StoreError("target_conflict", "该作用域已有安装绑定，请通过已安装页维护", 409)
    elif not bindings.live(current) or current["revision"] != plan["binding_revision"]:
        raise StoreError("target_conflict", "安装记录已变化，请重新预览", 409)
    if action == "materialize":
        assert current is not None
        if (current["binding_scope"] == "user" or not current["needs_user_setup"]
                or user in current["initialized_users"]):
            raise StoreError("materialization_not_needed", "当前绑定不需要初始化用户组件", 409)
        if not inventory(state.root, current, user=user)[0]:
            raise StoreError("target_conflict", "已登记的共享或全局组件异常，请先核查", 409)
    if action != "uninstall":
        bindings.release(db, source, package, plan["version"], plan["package_sha256"], plan.get("manifest_digest"))
        if plan.get("config_targets") and db.execute("""SELECT 1 FROM package_bindings b
            WHERE b.package=? AND b.source!=? AND EXISTS (
                SELECT 1 FROM json_each(b.value, '$.configured_users') u WHERE u.value=?
            ) LIMIT 1""", (package, source, user)).fetchone():
            raise StoreError("target_conflict", "另一索引已登记此包 ID，不能接管原有配置和数据", 409)
    visible = [row for row in bindings.visible(db, user)
               if bindings.live(row) and row["source_id"] == source and (not current or row["id"] != current["id"])]
    if action == "uninstall":
        assert current is not None
        # A consumer of a shared/global dependency may belong to another profile.
        rows = db.execute("SELECT id,owner,scope,subject,value FROM package_bindings WHERE source=? AND active=1", (source,))
        for row in rows:
            if row["id"] == current["id"] or package not in json.loads(row["value"])["dependencies"]:
                continue
            if current["binding_scope"] != "user" or row["owner"] == user:
                raise StoreError("target_conflict", "仍有安装绑定依赖此能力，不能卸载", 409)
    else:
        for dependency in plan["dependencies"]:
            if not any(row["package_id"] == dependency and inventory(state.root, row, user=user)[0] for row in visible):
                raise StoreError("target_conflict", f"依赖 {dependency} 未安装或记录异常", 409)
    return current


def _projection(item):
    return {**item, "files": item.get("managed_files", item["files"])}


def check_plan(state, db, user, plan):
    old = _check_bindings(state, db, user, plan)
    action = plan["action"]
    previous = {item["target"]: item for item in old["components"]} if bindings.live(old) else {}
    if action == "materialize":
        if any(item["target"] in previous for item in plan["components"]):
            raise StoreError("materialization_not_needed", "该档案已初始化，无需重复执行", 409)
        previous = {}
    owned = bindings.owners(db, exclude=old["id"] if old else None)
    retained, reserved = bindings.retained(db, plan["source_id"], plan["package_id"])
    incoming = {item["target"]: item for item in plan["components"]}
    kept = {target for target in previous if target.casefold() in owned and target not in incoming}
    reused = set()
    changed = set(previous) - kept
    for item in previous.values():
        if item["target"] not in kept:
            for name, checksum in item["files"].items():
                _check_file(state.root, item, name, checksum, allow_missing=action in {"uninstall", "repair"})
    if action != "uninstall":
        for item in plan["components"]:
            relative = item["target"]
            target = guarded(state.root, relative)
            _case_conflict(state.root, relative)
            if item["kind"] == "agent" and guarded(state.root, f"agents/{item['name']}").exists():
                raise StoreError("target_conflict", "市场子智能体不能覆盖内置子智能体", 409)
            key = relative.casefold()
            actual = owned.get(key)
            if any(path != key and bindings.overlaps(key, path) for path in owned):
                raise StoreError("resource_conflict", "目标与另一个受管组件的目录重叠", 409)
            if actual:
                if not bindings.same_component(actual, _projection(item)):
                    raise StoreError("resource_conflict", "同路径组件仍被其他绑定使用，不能替换", 409)
                checked = [_check_file(state.root, actual, name, checksum, allow_missing=action == "repair")
                           for name, checksum in actual["files"].items()]
                if all(raw is not None for raw in checked) and all(
                    guarded(state.root, relative + "/" + name).is_file() for name in actual["seeds"]
                ):
                    reused.add(relative)
                    changed.discard(relative)
                    continue
            if key in reserved or target.is_file() or (target.exists() and relative not in previous and key not in retained):
                raise StoreError("target_conflict", f"市场不拥有现有目标：{relative}", 409)
            if item["kind"] == "message_route" and relative in previous and action == "update":
                if previous[relative].get("machine_id") != item.get("machine_id"):
                    raise StoreError("target_conflict", "就地更新不能更改消息路由机器标识", 409)
            changed.add(relative)
            managed = previous.get(relative, {}).get("files", {})
            for name in item["files"]:
                path = guarded(state.root, f"{relative}/{name}")
                _case_conflict(state.root, f"{relative}/{name}")
                if path.exists() and name not in managed and name not in item["seeds"]:
                    raise StoreError("target_conflict", f"不能覆盖非市场文件：{relative}/{name}", 409)
            if target.exists():
                # Component packages must not claim control of runtime-owned seeds.
                for name in item["seeds"]:
                    existing = guarded(state.root, f"{relative}/{name}")
                    if existing.exists() and not existing.is_file():
                        raise StoreError("target_conflict", f"配置目标不是普通文件：{relative}/{name}", 409)
        if action == "update" and old is not None and "message_route" in old["kinds"]:
            if {k for k, c in previous.items() if c["kind"] == "message_route"} != {
                    k for k, c in incoming.items() if c["kind"] == "message_route"}:
                raise StoreError("target_conflict", "就地更新不能替换路由平台", 409)
        _check_message_routes(state, plan["components"], previous)
    config_paths = {item["path"].replace("{user}", user) for item in plan.get("config_targets", {}).values()}
    bindings.check_occupancy(state, db, changed | config_paths, binding_id=old["id"] if bindings.live(old) else None)
    return old, previous, kept, reused


def check_component(root, item, user):
    for name, checksum in item["files"].items():
        _check_file(root, item, name, checksum)
    for name in item["seeds"]:
        if not guarded(root, item["target"] + "/" + name).is_file():
            raise StoreError("target_conflict", "组件的运行时配置文件缺失", 409)
    _, enabled = component_static(root, guarded(root, item["target"]), item, item.get("subject_user") or user)
    return enabled


def inventory(root, binding, *, user=None):
    enabled = []
    try:
        for item in (bindings.for_user(binding, user) if user else binding["components"]):
            state = check_component(root, item, user or binding["user"])
            if state is not None:
                enabled.append(state)
        return True, (all(enabled) if enabled else None)
    except (StoreError, OSError):
        return False, None


def recovered_commit(state, db, task):
    """Only a matching committed binding and checked files can resolve a crash."""
    if not task.get("committed"):
        return False
    binding = bindings.get(db, task["user"], binding_id=task["receipt"]["binding_id"])
    if not binding or binding["last_task_id"] != task["store_task_id"]:
        return False
    if (binding["revision"] != task["receipt"].get("binding_revision")
            or binding["version"] != task["receipt"].get("version")):
        return False
    if task["action"] != "uninstall":
        return bindings.live(binding) and inventory(state.root, binding)[0]
    try:
        return binding["status"] == "uninstalled" and not binding["components"] and all(
            not guarded(state.root, item["target"] + "/" + name).exists()
            for item in task.get("previous_components", []) if item["target"] not in task["receipt"].get("retained_shared", [])
            for name in item["files"]
        )
    except (StoreError, OSError):
        return False


def _check_message_routes(state, packages, previous):
    new = [item for item in packages if item["kind"] == "message_route"]
    if not new:
        return
    ids, platforms = set(), set()
    base = guarded(state.root, "message/out")
    if base.is_dir():
        for directory in base.iterdir():
            if not (directory / "message.json").is_file() or directory.relative_to(state.root).as_posix() in previous:
                continue
            config = guarded(state.root, (directory / "message.json").relative_to(state.root).as_posix())
            from .contracts import object_from
            raw = object_from(config.read_bytes(), "target_conflict")
            ids.add(str(raw.get("machine_id", "")).casefold())
            platforms.add(str(raw.get("platform", "")).casefold())
    for item in new:
        machine = item["machine_id"].casefold()
        platform = item["name"].casefold()
        if machine in ids or platform in platforms:
            raise StoreError("target_conflict", "消息路由平台或 machine_id 已被占用", 409)
        ids.add(machine)
        platforms.add(platform)


class Change:
    """Back up individual owned files. Never move a user's entire module tree."""

    def __init__(self, state, task, cancellation):
        self.root = state.root
        self.directory = guarded(state.directory, f"backups/{task['store_task_id']}")
        self.cancel = cancellation
        self.operations = []
        self.directories = []
        self.published = 0

    def check(self):
        if self.cancel.is_set():
            raise StoreError("cancelled", "已请求取消市场写入", 409)

    def add(self, relative, content, before, *, secret=False):
        self.check()
        if before is not None or content is not None:
            self.operations.append((relative, content, managed_digest(before), secret))

    def _ensure_parent(self, path, secret=False):
        missing = []
        directory = path.parent
        while not directory.exists():
            missing.append(directory)
            directory = directory.parent
        for item in reversed(missing):
            if secret and item == path.parent:
                private_directory(item)
            else:
                item.mkdir()
            self.directories.append(item)

    def prepare(self):
        self.directory.mkdir(parents=True, exist_ok=False)
        log = []
        for i, (relative, content, expected, secret) in enumerate(self.operations):
            self.check()
            path = guarded(self.root, relative)
            if expected is not None:
                if secret:
                    check_private(path.parent)
                    check_private(path, directory=False)
                body = _read_bytes(path)
                if body is None or digest(body) != expected:
                    raise StoreError("target_conflict", "文件在备份前发生变化", 409)
                if secret:
                    directory = self.directory / "private"
                    private_directory(directory)
                    write_secret(directory / str(i), body)
                else:
                    atomic_write(self.directory / str(i), body)
            log.append({"path": relative, "before": expected if not secret else None,
                        "after": digest(content) if content is not None and not secret else None,
                        "existed": expected is not None, "secret": secret})
        # Secret bytes are separate ACL-restricted copies, never part of the journal or export.
        atomic_write(self.directory / "transaction.json", dumps(log).encode())

    def apply(self):
        for relative, content, expected, secret in self.operations:
            self.check()
            path = guarded(self.root, relative)
            if secret and path.exists():
                check_private(path.parent)
                check_private(path, directory=False)
            if _checksum(path) != expected:
                raise StoreError("target_conflict", "文件在备份后被其他操作修改", 409)
            self._ensure_parent(path, secret)
            if content is None:
                path.unlink()
            else:
                (write_secret if secret else atomic_write)(path, content)
            self.published += 1

    def rollback(self):
        for i in range(self.published - 1, -1, -1):
            relative, content, expected, secret = self.operations[i]
            path = guarded(self.root, relative)
            if secret:
                check_private(path.parent)
                check_private(path, directory=False)
            if _checksum(path) != (digest(content) if content is not None else None):
                raise StoreError("rollback_failed", "回滚时发现外部文件改动，已保留现场", 409, effects="unknown")
            if expected is None:
                path.unlink()
            else:
                original = self.directory / (f"private/{i}" if secret else str(i))
                if secret:
                    check_private(original.parent)
                    check_private(original, directory=False)
                (write_secret if secret else atomic_write)(path, original.read_bytes())
        for path in reversed(self.directories):
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()

    def clear_secret_backups(self):
        for i, (_, _, expected, secret) in enumerate(self.operations):
            if secret and expected is not None:
                (self.directory / f"private/{i}").unlink(missing_ok=True)


def _config_edits(state, task, submissions, change, *, shared):
    if task["action"] == "uninstall":
        return
    files = {}
    for key, target in task["config_targets"].items():
        values = submissions[target["secret"]]
        if key not in values:
            continue
        relative = target["path"].replace("{user}", task["user"])
        if relative not in files:
            path = guarded(state.root, relative)
            if target["secret"] and path.parent.exists():
                check_private(path.parent)
                if path.exists():
                    check_private(path, directory=False)
            original = _read_bytes(path, _MAX_CONFIG)
            prior = {}
            if original is not None:
                try:
                    prior = yaml.safe_load(original.decode("utf-8"))
                except (yaml.YAMLError, ValueError, RecursionError):
                    raise StoreError("target_conflict", "现有市场配置无法安全解析", 409) from None
                if not isinstance(prior, dict):
                    raise StoreError("target_conflict", "现有市场配置不是对象", 409)
            files[relative] = prior, target["secret"], original
        prior, _, original = files[relative]
        if shared and target["key"] in prior and prior[target["key"]] != values[key]:
            raise StoreError("configuration_conflict", "另一条绑定使用同一档案的包配置，不能覆盖不同的答案", 409)
        prior[target["key"]] = values[key]
    for relative, (value, secret, original) in files.items():
        encoded = yaml.safe_dump(value, allow_unicode=True).encode("utf-8")
        if encoded != original:
            change.add(relative, encoded, original, secret=secret)


def _plan_edits(state, task, new, previous, change, *, kept, reused):
    replacements = {item["target"]: files for item, files in new}
    removals, additions = [], []
    missing_ok = task["action"] in {"uninstall", "repair"}
    for relative, old in previous.items():
        if relative in kept:
            continue
        for name in old["files"].keys() - replacements.get(relative, {}).keys():
            before = _check_file(state.root, old, name, old["files"][name], allow_missing=missing_ok)
            removals.append((relative + "/" + name, None, before))
    for item, files in new:
        if item["target"] in reused:
            continue
        old = previous.get(item["target"])
        for name, body in files.items():
            relative = item["target"] + "/" + name
            path = guarded(state.root, relative)
            if name in item["seeds"] and path.exists():
                continue
            before = _check_file(state.root, old, name, old["files"][name], allow_missing=missing_ok) if old and name in old["files"] else None
            additions.append((relative, body, before))

    def order(row, *, remove=False):
        anchor = Path(row[0]).name in _ANCHOR
        return (not anchor if remove else anchor), row[0]

    for relative, body, before in sorted(removals, key=lambda row: order(row, remove=True)) + sorted(additions, key=order):
        change.add(relative, body, before)


def _update_status(state, task, status):
    task["status"] = status
    with state.db(write=True) as db:
        row = state.task(db.execute("SELECT * FROM tasks WHERE id=?", (task["store_task_id"],)).fetchone())
        if row.get("cancel_requested"):
            raise StoreError("cancelled", "已请求取消市场写入", 409)
        state.save_task(db, task)


def _apply_ownership(state, corrections, user, reused):
    for item in corrections:
        hashes = {}
        for name in item["files"].keys() - set(item["seeds"]):
            path = guarded(state.root, item["target"] + "/" + name)
            checksum = _checksum(path, module_manifest=item["kind"] in {"sense", "expand"} and name == "module.yaml")
            if checksum != item["managed_files"][name] or (item["target"] not in reused and _checksum(path) != item["files"][name]):
                raise StoreError("verification_failed", f"目标文件未通过写后校验：{item['target']}/{name}", 409)
            hashes[name] = checksum
        for name in item["seeds"]:
            if not guarded(state.root, item["target"] + "/" + name).is_file():
                raise StoreError("verification_failed", "声明的数据种子缺失", 409)
        component_static(state.root, guarded(state.root, item["target"]), item, item["subject_user"] or user)
        item["files"] = hashes
        item.pop("managed_files", None)


def _commit(state, task, old, previous, new, change, kept):
    user, source, package, action = (task[key] for key in ("user", "source_id", "package_id", "action"))
    current_time = now()
    if action == "uninstall":
        value = {**old, "status": "uninstalled", "retained_targets": sorted(
            set(old.get("retained_targets", [])) | (set(previous) - kept)
        ), "components": [], "restart_required": False}
        components = []
    elif action == "materialize":
        value = {**old, "initialized_users": sorted(set(old["initialized_users"]) | {user}),
                 "configured_users": sorted(set(old.get("configured_users", [])) | {user})}
        components = [*old["components"], *new]
    else:
        initialized = task["materialization_users"]
        configured = set(old.get("configured_users", [])) if bindings.live(old) else set()
        value = {
            "id": old["id"] if bindings.live(old) else task["store_task_id"],
            "user": user, "source_id": source, "package_id": package, "name": task["name"],
            "version": task["version"], "package_sha256": task["package_sha256"],
            "manifest_digest": task["manifest_digest"], "compatibility": task["compatibility"],
            "install_scope": task["install_scope"], "status": "installed", "ownership": "store",
            "binding_scope": task["binding_scope"], "kinds": task["kinds"], "dependencies": task["dependencies"],
            "installed_at": old["installed_at"] if bindings.live(old) else current_time,
            "questionnaire_digest": task["questionnaire_digest"],
            "needs_user_setup": task["needs_user_setup"], "initialized_users": initialized,
            "configured_users": sorted(configured | ({user} if task.get("config_targets") else set())),
            "permissions": task["permissions"], "network_domains": task["network_domains"],
            "restart_required": task["restart_required"],
            "retained_targets": sorted((set(old.get("retained_targets", [])) if old else set())
                                        | (set(previous) - {item["target"] for item in new} - kept)),
        }
        components = new
    if task.get("setup"):
        value.update(setup=task["setup"], setup_status="pending", runtime_status="unchecked")
    value["revision"] = old["revision"] + 1 if bindings.live(old) else 1
    if value["restart_required"]:
        value["restart_changed_at"] = current_time
    value.update(updated_at=current_time, last_task_id=task["store_task_id"])
    with state.db(write=True) as db:
        row = state.task(db.execute("SELECT * FROM tasks WHERE id=?", (task["store_task_id"],)).fetchone())
        change.check()
        if row.get("cancel_requested"):
            raise StoreError("cancelled", "已请求取消，未提交安装记录", 409)
        if action != "uninstall":
            bindings.release(db, source, package, task["version"], task["package_sha256"], task["manifest_digest"], record=True)
        bindings.save(db, value, components)
        receipt = {"status": value["status"], "binding_id": value["id"], "backup_id": task["store_task_id"],
                   "binding_revision": value["revision"],
                   "restart_required": task["restart_required"], "version": value["version"],
                   "targets": task["targets"],
                   "retained_shared": sorted(kept)}
        recorded = {**task, "status": "verifying", "committed": True, "receipt": receipt,
                    "install_status": "committed", "installed_at": current_time}
        if task.get("setup"):
            recorded["setup_status"] = "pending"
        state.save_task(db, recorded)
    task.update(recorded)


def apply(state, task, payload, submissions, cancel_event):
    new = list(zip(payload.components, payload.contents)) if payload else []
    change = Change(state, task, cancel_event)
    with ExitStack() as locks:
        locked = set()
        try:
            locks.enter_context(bindings.gate(state, cancel_event=cancel_event))
            # The resource gate already excludes other package writers. Don't
            # hold a SQLite transaction while waiting for a running module.
            with state.db() as db:
                old, previous, kept, reused = check_plan(state, db, task["user"], task)
                shared = bindings.shared_config(db, task, exclude=old["id"] if old else None)
            for item in sorted(task["components"] + task.get("previous_components", []), key=lambda c: c["target"]):
                if item["kind"] == "message_route" and item["target"] not in locked:
                    from message.route_lease import acquire
                    directory = guarded(state.root, item["target"])
                    if directory.is_dir():
                        try:
                            locks.enter_context(acquire(directory))
                        except OSError as exc:
                            raise StoreError("resource_occupied", "消息路由仍在运行，请先停止对应路由", 409) from exc
                        locked.add(item["target"])
                if item["kind"] in {"sense", "expand"} and item["target"] not in locked:
                    directory = guarded(state.root, item["target"])
                    if directory.is_dir():
                        locks.enter_context(module_execution_lock(directory, timeout=15, cancel_event=cancel_event))
                        locked.add(item["target"])
            _plan_edits(state, task, new, previous, change, kept=kept, reused=reused)
            _config_edits(state, task, submissions, change, shared=shared)
            _update_status(state, task, "installing")
            change.prepare()
            change.apply()
            _update_status(state, task, "verifying")
            corrections = [item for item, _ in new]
            _apply_ownership(state, corrections, task["user"], reused)
            for relative, content, _, _ in change.operations:
                actual = _checksum(guarded(state.root, relative))
                if actual != (digest(content) if content is not None else None):
                    raise StoreError("verification_failed", "目标文件未通过写后校验", 409)
            if task["action"] == "uninstall" and any(
                guarded(state.root, item["target"] + "/" + name).exists()
                for item in previous.values() if item["target"] not in kept for name in item["files"]
            ):
                raise StoreError("verification_failed", "登记位置仍有组件文件，未提交卸载记录", 409)
            _commit(state, task, old, previous, corrections, change, kept)
        except (OSError, sqlite3.Error, StoreError, ModuleRuntimeError) as exc:
            if task.get("committed"):
                raise
            effects = "none"
            if change.published or change.directories:
                try:
                    change.rollback()
                    effects = "rolled_back"
                except (OSError, StoreError):
                    raise StoreError("rollback_failed", "无法安全回滚；已保留事务备份和现场", 409, effects="unknown") from None
            change.clear_secret_backups()
            code = exc.code if isinstance(exc, StoreError) else "cancelled" if isinstance(exc, ModuleRuntimeCancelled) else "install_failed"
            raise StoreError(code, "安装事务未提交", 409, effects=effects) from None
        change.clear_secret_backups()
        return task["receipt"]
