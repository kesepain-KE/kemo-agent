"""Sources and catalog share one projection for shop and GitHub indexes."""

from __future__ import annotations

import json
from urllib.parse import urljoin
from uuid import uuid4

from packaging.version import Version

from . import network
from .contracts import ID, SCOPES, IndexEntry, SourceInput, StoreError, compatible, digest, dumps, model, normalize_tags, now, object_from
from .state import State

INDEX_MAX = 2 * 1024 * 1024
MAX_SOURCES = 16
MAX_ENTRIES = 500
_LINKS = ("source_url", "readme_url", "issues_url", "privacy_url")


def _links(entry, base):
    def url(value):
        return network.reference_url(urljoin(base, value), base) if value else None

    entry["package_url"] = network.http_url(urljoin(base, entry["package_url"]))
    for key in _LINKS:
        if entry.get(key):
            entry[key] = url(entry[key])
    entry["images"] = [url(value) for value in entry.get("images", []) if value]
    if entry.get("developer", {}).get("avatar_url"):
        entry["developer"]["avatar_url"] = url(entry["developer"]["avatar_url"])
    return entry


def source_input(name, url, enabled):
    value = model(SourceInput, {"name": name, "url": url, "enabled": enabled}, "invalid_request")
    if not value.name.strip():
        raise StoreError("invalid_request", "索引源名称不能为空")
    _, kind = network.index_request(value.url)
    return {"name": value.name.strip(), "url": value.url, "enabled": value.enabled, "kind": kind}


def source_key(url):
    address, kind = network.index_request(url)
    return "src-" + digest((address.casefold() if kind == "github" else address).encode())[:32]


def read_index(data: bytes, base: str) -> list[dict]:
    index = object_from(data, "index_invalid")
    packages = index.get("packages")
    if type(index.get("schema_version")) is not int or index["schema_version"] != 1 or not isinstance(packages, list) or len(packages) > MAX_ENTRIES:
        raise StoreError("index_invalid", "索引需要 schema_version=1，且最多包含 500 个版本条目")
    rows, seen = [], set()
    for row in packages:
        entry = model(IndexEntry, row, "index_invalid").model_dump(exclude_none=True)
        key = entry["id"], Version(entry["version"])
        if key in seen:
            raise StoreError("index_invalid", "同一索引包含重复的能力版本")
        seen.add(key)
        rows.append(_links(entry, base))
    return rows


class Catalog:
    def __init__(self, state: State):
        self.state = state

    @property
    def version(self):
        return Version(object_from((self.state.root / "version.json").read_bytes(), "internal_error")["version"])

    @staticmethod
    def _sources(db, user):
        return [json.loads(row["value"]) for row in db.execute(
            "SELECT value FROM sources WHERE user=? ORDER BY rowid", (user,)
        )]

    @staticmethod
    def source(db, user, source_id):
        row = db.execute("SELECT value FROM sources WHERE user=? AND id=?", (user, source_id)).fetchone()
        if not row:
            raise StoreError("source_not_found", "索引源不存在", 404)
        return json.loads(row["value"])

    def sources(self, user):
        with self.state.db() as db:
            return {"sources": [self.public_source(row) for row in self._sources(db, user)]}

    @staticmethod
    def public_source(row):
        return {**{k: v for k, v in row.items() if k not in {"entries", "revision"}},
                "package_count": len({entry["id"] for entry in row["entries"]})}

    def save_source(self, user, data: SourceInput, source_id=None):
        value = source_input(data.name, data.url, data.enabled)
        with self.state.db(write=True) as db:
            sources = self._sources(db, user)
            old = self.source(db, user, source_id) if source_id else None
            if not old and len(sources) >= MAX_SOURCES:
                raise StoreError("source_limit", "当前用户最多配置 16 个索引源", 409)
            if any(row["url"] == value["url"] and row["id"] != source_id for row in sources):
                raise StoreError("source_conflict", "索引源已存在", 409)
            key = source_key(value["url"])
            changed = not old or old["url"] != value["url"]
            if old and not changed:
                key = old["id"]
            elif old and key != old["id"]:
                if db.execute("SELECT 1 FROM bindings WHERE user=? AND source=? LIMIT 1", (user, old["id"])).fetchone():
                    raise StoreError("source_conflict", "已有安装记录的源不能更换网址；请新增索引源", 409)
                db.execute("DELETE FROM sources WHERE user=? AND id=?", (user, old["id"]))
            if any(row["id"] == key and row["id"] != source_id for row in sources):
                raise StoreError("source_conflict", "此索引地址已配置", 409)
            row = {**(old or {}), **value, "id": key, "revision": uuid4().hex}
            if changed:
                row.update(entries=[], status="pending")
                row.pop("last_error", None)
                row.pop("last_refreshed_at", None)
            db.execute("INSERT INTO sources VALUES (?,?,?) ON CONFLICT (user,id) DO UPDATE SET value=excluded.value",
                       (user, key, dumps(row)))
        if value["enabled"] and (changed or old is not None and not old["enabled"]):
            self.refresh(user, key, report=False)
        return {"ok": True}

    def remove_source(self, user, source_id):
        with self.state.db(write=True) as db:
            self.source(db, user, source_id)
            db.execute("DELETE FROM sources WHERE user=? AND id=?", (user, source_id))
        return {"ok": True}

    def refresh(self, user, source_id, *, report=True):
        with self.state.db() as db:
            source = self.source(db, user, source_id)
        url, kind = network.index_request(source["url"])
        error = None
        try:
            raw, final = network.fetch(url, INDEX_MAX, size_code="index_invalid", source_url=source["url"])
            if kind == "github":
                repo_path = url.split("/repos/", 1)[1].split("/contents/", 1)[0]
                final = f"https://raw.githubusercontent.com/{repo_path}/HEAD/kemo-index.json"
            source.update(entries=read_index(raw, final), status="ready")
            source.pop("last_error", None)
        except StoreError as exc:
            error = exc
            source.update(status="error", last_error=str(exc))
        source["last_refreshed_at"] = now()
        with self.state.db(write=True) as db:
            current = self.source(db, user, source_id)
            if current["revision"] != source["revision"]:
                raise StoreError("source_conflict", "索引源在刷新期间已改变", 409)
            source["revision"] = uuid4().hex
            db.execute("UPDATE sources SET value=? WHERE user=? AND id=?", (dumps(source), user, source_id))
        if error and report:
            raise error
        return {"ok": True}

    def candidates(self, source, package_id):
        rows = sorted((e for e in source["entries"] if e["id"] == package_id),
                      key=lambda e: Version(e["version"]), reverse=True)
        return rows

    def best(self, rows):
        return next((e for e in rows if compatible(e, self.version)), rows[0] if rows else None)

    def _public(self, source, row, binding=None):
        value = {key: item for key, item in row.items() if key not in {"sha256", "package_url", "description"}}
        value.update(source_id=source["id"], source_name=source["name"],
                     source_trust="third_party", compatible=compatible(row, self.version))
        if source["status"] != "ready" or not source["enabled"]:
            value["status"] = "unavailable"
        elif binding and binding["status"] != "uninstalled" and not row.get("method"):
            value["status"] = ("update_available" if value["compatible"]
                               and Version(row["version"]) > Version(binding["version"])
                               and "message_route" not in binding["kinds"] else "installed")
        return value

    def _inventory(self, db, user):
        return {(row["source"], row["package"]): json.loads(row["value"]) for row in db.execute(
            "SELECT source,package,value FROM bindings WHERE user=?", (user,)
        )}

    def catalog(self, user, *, q, kinds, sort, source, only_compatible, page, page_size, tags=()):
        wanted = {value for value in kinds.split(",") if value}
        if not wanted <= set(SCOPES) or sort not in {"relevance", "updated", "downloads", "name"}:
            raise StoreError("invalid_request", "筛选或排序参数无效")
        try:
            wanted_tags = set(normalize_tags(list(tags)))
        except ValueError as exc:
            raise StoreError("invalid_request", str(exc)) from None
        words = q.casefold().split()
        results, errors, available_tags = [], [], set()
        with self.state.db() as db:
            bindings = self._inventory(db, user)
            for origin in self._sources(db, user):
                if not origin["enabled"]:
                    continue
                if origin.get("last_error"):
                    errors.append({"source_id": origin["id"], "source_name": origin["name"], "message": origin["last_error"]})
                if source and source != "third_party":
                    continue
                packages = {}
                for entry in origin["entries"]:
                    packages.setdefault(entry["id"], []).append(entry)
                for key, versions in packages.items():
                    entry = self.best(sorted(versions, key=lambda e: Version(e["version"]), reverse=True))
                    row = self._public(origin, entry, bindings.get((origin["id"], key)))
                    available_tags.update(row["tags"])
                    if ((only_compatible and not row["compatible"]) or not wanted <= {row["primary_kind"], *row["kinds"]}
                            or not wanted_tags <= set(row["tags"])):
                        continue
                    haystack = " ".join((row["name"], row["summary"], row.get("developer", {}).get("name", ""),
                                         key, *row["tags"])).casefold()
                    if all(word in haystack for word in words):
                        results.append(row)
        results.sort(key=lambda row: (row["name"].casefold(), row["source_id"], row["id"]))
        if sort == "downloads":
            results.sort(key=lambda row: row.get("downloads", 0), reverse=True)
        elif sort == "updated":
            results.sort(key=lambda row: row.get("published_at", ""), reverse=True)
        elif sort == "relevance":
            results.sort(key=lambda row: (row.get("status") != "unavailable", row["compatible"],
                                            all(word in row["name"].casefold() for word in words)), reverse=True)
        total = len(results)
        offset = (page - 1) * page_size
        return {"packages": results[offset:offset + page_size], "total": total,
                "total_pages": max(1, (total + page_size - 1) // page_size), "source_errors": errors,
                "available_tags": sorted(available_tags)}

    def details(self, user, source_id, package_id):
        with self.state.db() as db:
            origin = self.source(db, user, source_id)
            binding = self.state.binding(db, user, source=source_id, package=package_id)
        versions = self.candidates(origin, package_id)
        row = self.best(versions)
        if row is None:
            raise StoreError("package_not_found", "索引未收录此能力", 404)
        result = {"package": self._public(origin, row, binding),
                  "versions": [self._public(origin, version, binding) for version in versions],
                  "network_domains": row["network_domains"], "data_policy": "卸载默认保留配置和用户数据。"}
        if "description" in row:
            result["description"] = row["description"]
        return result

    def get_entry(self, user, source_id, package_id, *, version=None, installable=False):
        with self.state.db() as db:
            origin = self.source(db, user, source_id)
        if not origin["enabled"] or origin["status"] != "ready":
            raise StoreError("source_unavailable", "请先启用并刷新索引源", 409)
        rows = self.candidates(origin, package_id)
        if installable:
            rows = [row for row in rows if not row.get("method")]
        row = next((row for row in rows if row["version"] == version), None) if version else self.best(rows)
        if not row:
            raise StoreError("package_not_found", "索引未收录此能力版本", 404)
        if not compatible(row, self.version):
            raise StoreError("incompatible_version", "安装包不兼容当前 Kemo 版本", 409)
        return origin, row

    def favorites(self, user):
        with self.state.db() as db:
            origins = {row["id"]: row for row in self._sources(db, user)}
            bindings = self._inventory(db, user)
            result = []
            for entry in db.execute("SELECT source,package FROM favorites WHERE user=? ORDER BY rowid", (user,)):
                source_id, package_id = entry["source"], entry["package"]
                origin = origins.get(source_id)
                row = self.best(self.candidates(origin, package_id)) if origin else None
                value = {"source_id": source_id, "package_id": package_id}
                if row:
                    value["package"] = self._public(origin, row, bindings.get((source_id, package_id)))
                result.append(value)
        return {"favorites": result}

    def favorite(self, user, source_id, package_id, save):
        if not ID.fullmatch(source_id) or not ID.fullmatch(package_id):
            raise StoreError("invalid_request", "能力标识无效")
        with self.state.db(write=True) as db:
            if save:
                origin = self.source(db, user, source_id)
                if not self.candidates(origin, package_id):
                    raise StoreError("package_not_found", "索引未收录此能力", 404)
                db.execute("INSERT OR IGNORE INTO favorites VALUES (?,?,?)", (user, source_id, package_id))
            else:
                db.execute("DELETE FROM favorites WHERE user=? AND source=? AND package=?", (user, source_id, package_id))
        return {"ok": True}
