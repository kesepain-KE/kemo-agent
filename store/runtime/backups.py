"""Export market metadata only. Import never installs or starts a task."""

from __future__ import annotations

import io
import zipfile
from uuid import uuid4

from .catalog import MAX_SOURCES, source_input, source_key
from .contracts import ID, SHA, StoreError, dumps, object_from
from .packages import zip_files
from .state import guarded
from web.services._io import atomic_write

_FILE = "market-backup.json"


def export(market, user):
    state = market.state
    with state.db() as db:
        sources = [{k: row[k] for k in ("id", "url", "name", "enabled")} for row in market.catalog._sources(db, user)]
        favorites = [list(row) for row in db.execute("SELECT source,package FROM favorites WHERE user=?", (user,))]
        bindings = [{k: item[k] for k in ("source_id", "package_id", "version", "status", "package_sha256", "components")}
                    for item in market.catalog._inventory(db, user).values()]
        agent = market.queue._settings_agent(db, user)
        tasks = [{k: task[k] for k in ("store_task_id", "action", "status", "package_id", "created_at")}
                 for row in db.execute("SELECT * FROM tasks WHERE user=? ORDER BY seq DESC LIMIT 100", (user,))
                 if (task := state.task(row))]
    data = {"schema_version": 1, "sources": sources, "favorites": favorites, "agent_name": agent,
            "installations": bindings, "task_history": tasks}
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(_FILE, dumps(data))
    relative = f"market-backup-{uuid4().hex[:12]}.zip"
    atomic_write(guarded(state.root, f"users/{user}/download/{relative}"), result.getvalue())
    return {"relative_path": relative}


def _id(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def _check(data):
    if (type(data.get("schema_version")) is not int or data["schema_version"] != 1 or
            set(data) - {"schema_version", "sources", "favorites", "agent_name", "installations", "task_history"}):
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
    with market.state.db() as db:
        conflicts = _conflicts(market, db, user, data)
    token = uuid4().hex
    # Foreign file paths, task history and install records stay out of local execution state.
    market.state.save_preview(user, token, {"action": "backup", "sources": data["sources"], "favorites": data["favorites"]})
    return {"preview_id": token, "version": 1, "conflicts": conflicts,
            "changes": [f"合并 {len(data['sources'])} 个索引源与 {len(data['favorites'])} 条收藏。",
                        f"{len(data['installations'])} 条安装记录和 {len(data['task_history'])} 条历史仅供查阅，不导入或重放。",
                        "保留本机安装代理与配置；新增来源需手动刷新。"]}


def restore(market, user, token):
    state = market.state
    with state.db(write=True) as db:
        data = state.preview(db, user, token, action="backup")
        if _conflicts(market, db, user, data):
            raise StoreError("backup_conflict", "索引源存在冲突，未导入数据", 409)
        for row in data["sources"]:
            key = row["id"]
            value = {**source_input(row["name"], row["url"], row["enabled"]), "id": key, "status": "pending",
                     "entries": [], "revision": uuid4().hex}
            db.execute("INSERT OR IGNORE INTO sources VALUES (?,?,?)", (user, key, dumps(value)))
        for source, package in data["favorites"]:
            db.execute("INSERT OR IGNORE INTO favorites VALUES (?,?,?)", (user, source, package))
        db.execute("DELETE FROM previews WHERE id=?", (token,))
    return {"ok": True}
