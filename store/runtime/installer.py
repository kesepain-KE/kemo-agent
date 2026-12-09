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

from .contracts import StoreError, digest, dumps, now
from .packages import EXPANDED_MAX, component_static
from .state import check_private, guarded, private_directory, write_secret

_MAX_CONFIG = 1024 * 1024
_ANCHOR = {"agent.json", "module.yaml", "message.json", "plugin.yaml", "SKILL.md"}


def _live(row):
    return row and row["status"] != "uninstalled"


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


def _file_digest(raw, *, module_manifest=False):
    if raw is None:
        return None
    if module_manifest:
        try:
            body = yaml.safe_load(raw)
            if isinstance(body, dict):
                raw = dumps({k: v for k, v in body.items() if k not in {"health", "recent_update"}}).encode()
        except (yaml.YAMLError, ValueError, TypeError, RecursionError):
            raise StoreError("target_conflict", "已登记的模块清单不可校验", 409) from None
    return digest(raw)


def _checksum(path, *, module_manifest=False):
    return _file_digest(_read_bytes(path), module_manifest=module_manifest)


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
    actual = _file_digest(raw, module_manifest=item["kind"] in {"sense", "expand"} and name == "module.yaml")
    if actual != wanted and (actual is not None or not allow_missing):
        raise StoreError("target_conflict", f"已登记的文件有变动：{item['target']}/{name}", 409)
    return raw


def _owned_seeds_in(db, current):
    result = set()
    for row in db.execute("SELECT id,value FROM bindings"):
        if current and row["id"] == current["id"]:
            continue
        other = json.loads(row["value"])
        if _live(other):
            result.update(item["target"].casefold() for item in other["components"])
        result.update(path.casefold() for path in other.get("retained_targets", []))
    return result


def _check_bindings(state, db, user, plan):
    current = state.binding(db, user, source=plan["source_id"], package=plan["package_id"])
    unsafe = db.execute("""
        SELECT 1 FROM tasks WHERE user=? AND status IN ('rollback_failed','interrupted_unknown')
        AND json_extract(value,'$.package_id')=? LIMIT 1
    """, (user, plan["package_id"])).fetchone()
    if unsafe:
        raise StoreError("task_interrupted_unknown", "此能力有未核清副作用的事务，请先检查诊断与备份", 409, effects="unknown")
    action = plan["action"]
    if action == "install":
        if _live(current):
            raise StoreError("target_conflict", "能力已安装，请通过已安装页更新", 409)
        if db.execute("SELECT 1 FROM bindings WHERE user=? AND package=? AND source!=? LIMIT 1",
                      (user, plan["package_id"], plan["source_id"])).fetchone():
            raise StoreError("target_conflict", "另一索引已登记此包 ID，不能接管原有配置和数据", 409)
    elif not _live(current) or (current["id"], current["last_task_id"]) != (plan["binding_id"], plan["binding_revision"]):
        raise StoreError("target_conflict", "安装记录已变化，请重新预览", 409)
    if action == "uninstall":
        for row in db.execute("SELECT value FROM bindings WHERE user=? AND source=?", (user, plan["source_id"])):
            other = json.loads(row["value"])
            if _live(other) and plan["package_id"] in other["dependencies"]:
                raise StoreError("target_conflict", f"仍被能力 {other['package_id']} 依赖", 409)
    else:
        for dependency in plan["dependencies"]:
            needed = state.binding(db, user, source=plan["source_id"], package=dependency)
            if not _live(needed) or not inventory(state.root, needed)[0]:
                raise StoreError("target_conflict", f"依赖 {dependency} 未安装或记录异常", 409)
    return current


def check_plan(state, db, user, plan):
    old = _check_bindings(state, db, user, plan)
    previous = {item["target"]: item for item in old["components"]} if _live(old) else {}
    retained = set(old.get("retained_targets", [])) if old else set()
    other = _owned_seeds_in(db, old)
    for item in previous.values():
        for name, checksum in item["files"].items():
            _check_file(state.root, item, name, checksum, allow_missing=plan["action"] in {"uninstall", "repair"})
    if plan["action"] != "uninstall":
        for item in plan["components"]:
            relative = item["target"]
            target = guarded(state.root, relative)
            _case_conflict(state.root, relative)
            if item["kind"] == "agent" and guarded(state.root, f"agents/{item['name']}").exists():
                raise StoreError("target_conflict", "市场子智能体不能覆盖内置子智能体", 409)
            if (relative.casefold() in other or target.is_file()
                    or (target.exists() and relative not in previous and relative not in retained)):
                raise StoreError("target_conflict", f"市场不拥有现有目标：{relative}", 409)
            if item["kind"] == "message_route" and relative in previous and plan["action"] == "update":
                raise StoreError("unsupported_scope", "消息路由的就地升级需专门审查", 409)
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
        _check_message_routes(state, plan["components"], previous)
    return old, previous


def inventory(root, binding):
    enabled = []
    try:
        for item in binding["components"]:
            for name, checksum in item["files"].items():
                _check_file(root, item, name, checksum)
            _, state = component_static(root, guarded(root, item["target"]), item, binding["user"])
            if state is not None:
                enabled.append(state)
        return True, (all(enabled) if enabled else None)
    except (StoreError, OSError):
        return False, None


def recovered_commit(state, db, task):
    """Only a matching committed binding and checked files can resolve a crash."""
    if not task.get("committed"):
        return False
    binding = state.binding(db, task["user"], source=task["source_id"], package=task["package_id"])
    if not binding or binding["last_task_id"] != task["store_task_id"]:
        return False
    if task["action"] != "uninstall":
        return _live(binding) and inventory(state.root, binding)[0]
    try:
        return binding["status"] == "uninstalled" and all(
            not guarded(state.root, item["target"] + "/" + name).exists()
            for item in task.get("previous_components", []) for name in item["files"]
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
            self.operations.append((relative, content, _file_digest(before), secret))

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


def _config_edits(state, task, submissions, change):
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
        files[relative][0][target["key"]] = values[key]
    for relative, (value, secret, original) in files.items():
        change.add(relative, yaml.safe_dump(value, allow_unicode=True).encode("utf-8"), original, secret=secret)


def _plan_edits(state, task, new, previous, change):
    replacements = {item["target"]: files for item, files in new}
    removals, additions = [], []
    missing_ok = task["action"] in {"uninstall", "repair"}
    for relative, old in previous.items():
        for name in old["files"].keys() - replacements.get(relative, {}).keys():
            before = _check_file(state.root, old, name, old["files"][name], allow_missing=missing_ok)
            removals.append((relative + "/" + name, None, before))
    for item, files in new:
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


def _apply_ownership(state, corrections, user):
    for item in corrections:
        hashes = {}
        for name in item["files"].keys() - set(item["seeds"]):
            path = guarded(state.root, item["target"] + "/" + name)
            checksum = _checksum(path, module_manifest=item["kind"] in {"sense", "expand"} and name == "module.yaml")
            if checksum is None or _checksum(path) != item["files"][name]:
                raise StoreError("verification_failed", f"目标文件未通过写后校验：{item['target']}/{name}", 409)
            hashes[name] = checksum
        for name in item["seeds"]:
            if not guarded(state.root, item["target"] + "/" + name).is_file():
                raise StoreError("verification_failed", "声明的数据种子缺失", 409)
        component_static(state.root, guarded(state.root, item["target"]), item, user)
        item["files"] = hashes


def _commit(state, task, old, previous, new, change):
    user, source, package, action = (task[key] for key in ("user", "source_id", "package_id", "action"))
    current_time = now()
    if action == "uninstall":
        value = {**old, "status": "uninstalled", "retained_targets": sorted(
            set(old.get("retained_targets", [])) | set(previous)
        ), "components": [], "restart_required": False}
    else:
        value = {
            "id": old["id"] if old else task["store_task_id"],
            "user": user, "source_id": source, "package_id": package, "name": task["name"],
            "version": task["version"], "package_sha256": task["package_sha256"],
            "install_scope": task["install_scope"], "status": "installed", "ownership": "store",
            "components": new, "kinds": task["kinds"], "dependencies": task["dependencies"],
            "installed_at": old["installed_at"] if _live(old) else current_time,
            "questionnaire_digest": task["questionnaire_digest"],
            "permissions": task["permissions"], "network_domains": task["network_domains"],
            "restart_required": task["restart_required"],
            "retained_targets": sorted((set(old.get("retained_targets", [])) if old else set())
                                       | (set(previous) - {item["target"] for item in new})),
        }
    value.update(updated_at=current_time, last_task_id=task["store_task_id"])
    with state.db(write=True) as db:
        row = state.task(db.execute("SELECT * FROM tasks WHERE id=?", (task["store_task_id"],)).fetchone())
        change.check()
        if row.get("cancel_requested"):
            raise StoreError("cancelled", "已请求取消，未提交安装记录", 409)
        db.execute("INSERT INTO bindings VALUES (?,?,?,?,?) ON CONFLICT (user,source,package) DO UPDATE SET value=excluded.value",
                   (value["id"], user, source, package, dumps(value)))
        receipt = {"status": value["status"], "binding_id": value["id"], "backup_id": task["store_task_id"],
                   "restart_required": task["restart_required"], "version": value["version"],
                   "targets": sorted({item["target"] for item in new} | set(previous))}
        recorded = {**task, "status": "verifying", "committed": True, "receipt": receipt}
        state.save_task(db, recorded)
    task.update(recorded)


def apply(state, task, payload, submissions, cancel_event):
    new = list(zip(payload.components, payload.contents)) if payload else []
    change = Change(state, task, cancel_event)
    with ExitStack() as locks:
        locked = set()
        try:
            # Reuse the same execution lock as manual module operations.
            for item in sorted(task["components"] + task.get("previous_components", []), key=lambda c: c["target"]):
                if item["kind"] in {"sense", "expand"} and item["target"] not in locked:
                    directory = guarded(state.root, item["target"])
                    if directory.is_dir():
                        locks.enter_context(module_execution_lock(directory, timeout=15, cancel_event=cancel_event))
                        locked.add(item["target"])
            with state.db() as db:
                old, previous = check_plan(state, db, task["user"], task)
            _plan_edits(state, task, new, previous, change)
            _config_edits(state, task, submissions, change)
            _update_status(state, task, "installing")
            change.prepare()
            change.apply()
            _update_status(state, task, "verifying")
            corrections = [item for item, _ in new]
            _apply_ownership(state, corrections, task["user"])
            for relative, content, _, _ in change.operations:
                actual = _checksum(guarded(state.root, relative))
                if actual != (digest(content) if content is not None else None):
                    raise StoreError("verification_failed", "目标文件未通过写后校验", 409)
            if task["action"] == "uninstall" and any(
                guarded(state.root, item["target"] + "/" + name).exists()
                for item in previous.values() for name in item["files"]
            ):
                raise StoreError("verification_failed", "登记位置仍有组件文件，未提交卸载记录", 409)
            _commit(state, task, old, previous, corrections, change)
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
