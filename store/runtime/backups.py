"""Export market metadata only. Import never installs or starts a task."""

from __future__ import annotations

import io
import json
import re
import zipfile
from uuid import uuid4

from . import bindings
from .catalog import MAX_SOURCES, source_input, source_key
from .contracts import ID, SHA, StoreError, dumps, object_from
from .packages import zip_files
from .references import public_snapshot
from .state import guarded
from web.services._io import atomic_write

_FILE = "market-backup.json"
_VERSION = 2
_MAX_REFERENCES = 800
_BINDING_IDENTITY = ("id", "source_id", "package_id", "binding_scope", "revision", "version", "package_sha256")
_OPAQUE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def export(market, user):
    state = market.state
    with state.db() as db:
        sources = [{k: row[k] for k in ("id", "url", "name", "enabled")} for row in market.catalog._sources(db, user)]
        favorites = [list(row) for row in db.execute("SELECT source,package FROM favorites WHERE user=?", (user,))]
        installs = [
            {**{k: item[k] for k in (*_BINDING_IDENTITY, "status")},
             "components": [{k: component[k] for k in ("kind", "name", "scope", "target")}
                            for component in bindings.for_user(item, user)]}
            for item in bindings.visible(db, user) if bindings.live(item)
        ]
        agent = market.queue._settings_agent(db, user)
        tasks = [{k: task[k] for k in ("store_task_id", "action", "status", "package_id", "created_at")}
                 for row in db.execute("SELECT * FROM tasks WHERE user=? ORDER BY seq DESC LIMIT 100", (user,))
                 if (task := state.task(row))]
        references = [
            {"run_id": row["run"], **public_snapshot(json.loads(row["snapshot"]))}
            for row in db.execute("""SELECT run,snapshot FROM package_references
                WHERE user=? ORDER BY rowid DESC LIMIT ?""", (user, _MAX_REFERENCES))
        ]
    data = {"schema_version": _VERSION, "sources": sources, "favorites": favorites, "agent_name": agent,
            "installations": installs, "task_history": tasks, "references": references}
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(_FILE, dumps(data))
    relative = f"market-backup-{uuid4().hex[:12]}.zip"
    atomic_write(guarded(state.root, f"users/{user}/download/{relative}"), result.getvalue())
    return {"relative_path": relative}


def _id(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def _check(data):
    version = data.get("schema_version")
    fields = {"schema_version", "sources", "favorites", "agent_name", "installations", "task_history"}
    if version == _VERSION:
        fields.add("references")
    if type(version) is not int or version not in (1, _VERSION) or set(data) - fields:
        raise StoreError("backup_invalid", "不是受支持的市场备份")
    for field, maximum in (("sources", MAX_SOURCES), ("favorites", 8000), ("installations", 8000), ("task_history", 100)):
        value = data.get(field)
        if not isinstance(value, list) or len(value) > maximum:
            raise StoreError("backup_invalid", "市场备份字段缺失或超过上限")
    ids = set()
    for source in data["sources"]:
        if not isinstance(source, dict) or set(source) != {"id", "url", "name", "enabled"} or not _id(source["id"]) or source["id"] in ids:
            raise StoreError("backup_invalid", "备份索引源格式无效")
        ids.add(source["id"])
        source_input(source["name"], source["url"], source["enabled"])
        if source["id"] != source_key(source["url"]):
            raise StoreError("backup_invalid", "索引源标识与原地址不一致")
    if any(not isinstance(item, list) or len(item) != 2 or not all(map(_id, item)) for item in data["favorites"]):
        raise StoreError("backup_invalid", "备份收藏格式无效")
    if not _id(data.get("agent_name")):
        raise StoreError("backup_invalid", "备份代理名格式无效")
    for item in data["installations"]:
        if (not isinstance(item, dict) or not all(_id(item.get(key)) for key in ("source_id", "package_id"))
                or not isinstance(item.get("package_sha256"), str) or not SHA.fullmatch(item["package_sha256"])):
            raise StoreError("backup_invalid", "备份安装记录摘要无效")
    if version == 1:
        return
    ids = set()
    for item in data["installations"]:
        if (not _opaque_id(item.get("id")) or item["id"] in ids
                or item.get("binding_scope") not in ("user", "shared", "global")
                or not _revision(item.get("revision")) or not _opaque_version(item.get("version"))):
            raise StoreError("backup_invalid", "备份绑定身份无效")
        ids.add(item["id"])
    refs = data.get("references")
    if not isinstance(refs, list) or len(refs) > _MAX_REFERENCES or any(
        not isinstance(item, dict) or set(item) != {
            "run_id", "binding_id", "binding_revision", "source_id", "package_id", "version", "client_reference_id",
        }
        or not all(_opaque_id(item[key]) for key in ("run_id", "binding_id", "client_reference_id"))
        or not all(_id(item[key]) for key in ("source_id", "package_id"))
        or not _revision(item["binding_revision"]) or not _opaque_version(item["version"])
        for item in refs
    ):
        raise StoreError("backup_invalid", "备份引用身份无效")


def _opaque_id(value):
    return isinstance(value, str) and _OPAQUE_ID.fullmatch(value) is not None


def _opaque_version(value):
    return isinstance(value, str) and bool(value) and len(value) <= 128


def _revision(value):
    return type(value) is int and value >= 1


def _conflicts(market, db, user, data):
    current = {row["id"]: row for row in market.catalog._sources(db, user)}
    values = {row["url"]: row["id"] for row in current.values()}
    conflicts = []
    if len(set(current) | {row["id"] for row in data["sources"]}) > MAX_SOURCES:
        conflicts.append("合并后索引源超过 16 个。")
    for source in data["sources"]:
        key, url = source["id"], source["url"]
        if (key in current and current[key]["url"] != url) or (url in values and values[url] != key):
            conflicts.append(f"索引源冲突：{source['name']}")
        values[url] = key
    for item in data.get("binding_identities", ()):
        current_binding = bindings.get(db, user, binding_id=item["id"])
        if current_binding and any(current_binding[key] != item[key] for key in _BINDING_IDENTITY):
            conflicts.append(f"绑定身份或修订冲突：{item['id']}")
    return conflicts


def preview(market, user, raw):
    try:
        files = zip_files(raw)
        if set(files) != {_FILE}:
            raise StoreError("backup_invalid", "ZIP 必须只包含市场备份清单")
        data = object_from(files[_FILE], "backup_invalid")
        _check(data)
    except StoreError:
        raise StoreError("backup_invalid", "无法识别备份，或文件未通过市场合同校验") from None
    token = uuid4().hex
    # Persist only the merge inputs and identities needed for a second conflict check.
    pending = {"action": "backup", "sources": data["sources"], "favorites": data["favorites"],
               "binding_identities": [{key: row[key] for key in _BINDING_IDENTITY} for row in data["installations"]]
               if data["schema_version"] == _VERSION else []}
    with market.state.db() as db:
        conflicts = _conflicts(market, db, user, pending)
    market.state.save_preview(user, token, pending)
    return {"preview_id": token, "version": data["schema_version"], "conflicts": conflicts,
            "changes": [f"合并 {len(data['sources'])} 个索引源与 {len(data['favorites'])} 条收藏。",
                        f"{len(data['installations'])} 条安装、{len(data['task_history'])} 条任务历史与 "
                        f"{len(data.get('references', []))} 条引用仅供查阅，不导入或重放。",
                        "保留本机安装代理与配置；新增来源可在发现页自动检查或手动刷新。"]}


def restore(market, user, token):
    state = market.state
    with state.db(write=True) as db:
        data = state.preview(db, user, token, action="backup")
        if _conflicts(market, db, user, data):
            raise StoreError("backup_conflict", "索引源或安装绑定存在冲突，未导入数据", 409)
        for row in data["sources"]:
            key = row["id"]
            value = {**source_input(row["name"], row["url"], row["enabled"]), "id": key, "status": "pending",
                     "entries": [], "revision": uuid4().hex}
            db.execute("INSERT OR IGNORE INTO sources VALUES (?,?,?)", (user, key, dumps(value)))
        for source, package in data["favorites"]:
            db.execute("INSERT OR IGNORE INTO favorites VALUES (?,?,?)", (user, source, package))
        db.execute("DELETE FROM previews WHERE id=?", (token,))
    return {"ok": True}
