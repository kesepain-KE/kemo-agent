"""Sources and catalog share one projection for shop and GitHub indexes."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin
from uuid import uuid4

from packaging.version import Version

from . import bindings, network
from .contracts import (
    ID, SCOPES, IndexEntry, IndexListing, SourceInput, StoreError, compatible, digest, dumps, model, normalize_tags, now,
    object_from,
)
from .state import State

INDEX_MAX = 2 * 1024 * 1024
MAX_SOURCES = 16
MAX_ENTRIES = 500
REFRESH_TTL = timedelta(minutes=30)
REFRESH_COOLDOWN = timedelta(seconds=30)
REFRESH_LEASE = timedelta(seconds=45)
REFRESH_CONCURRENCY = 2
_DEFAULTS_VERSION = 2
_COMMUNITY_RAW = "https://raw.githubusercontent.com/kesepain-KE/kemo-index-market/HEAD/kemo-index.json"
_COMMUNITY_REPO = "https://github.com/kesepain-KE/kemo-index-market"
BUILTIN_SOURCES = (
    {"name": "Kemo 社区索引 · Raw", "url": _COMMUNITY_RAW},
    {"name": "Kemo 社区索引 · GitHub API", "url": _COMMUNITY_REPO},
    {"name": "Kemo Market", "url": "https://kemo-market.kesepain.com/kemo-index.json"},
)
_LINKS = ("source_url", "readme_url", "issues_url", "privacy_url")


def _links(entry, base):
    def url(value):
        return network.reference_url(urljoin(base, value), base) if value else None

    try:
        if "package_url" in entry:
            entry["package_url"] = network.http_url(urljoin(base, entry["package_url"]))
        for key in _LINKS:
            if entry.get(key):
                entry[key] = url(entry[key])
        entry["images"] = [url(value) for value in entry.get("images", []) if value]
        if entry.get("developer", {}).get("avatar_url"):
            entry["developer"]["avatar_url"] = url(entry["developer"]["avatar_url"])
    except (ValueError, StoreError):
        raise StoreError("index_invalid", "索引包含无效链接") from None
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


_COMMUNITY_IDS = frozenset(map(source_key, (_COMMUNITY_RAW, _COMMUNITY_REPO)))


def _defaults_version(db, user):
    row = db.execute("SELECT * FROM source_defaults WHERE user=?", (user,)).fetchone()
    if row is None:
        return 0
    return row["version"] if "version" in row.keys() else 1


def _read_snapshot(data: bytes, base: str) -> tuple[list[dict], list[dict], bool]:
    index = object_from(data, "index_invalid")
    packages = index.get("packages")
    unavailable = index.get("unavailable_packages", [])
    incomplete = index.get("incomplete", False)
    if (type(index.get("schema_version")) is not int or index["schema_version"] != 1
            or not isinstance(packages, list) or not isinstance(unavailable, list)
            or len(packages) + len(unavailable) > MAX_ENTRIES or type(incomplete) is not bool):
        raise StoreError("index_invalid", "索引需要 schema_version=1，且最多包含 500 个版本条目")
    entries, blocked, seen = [], [], set()
    for rows_in, schema, rows in ((packages, IndexEntry, entries), (unavailable, IndexListing, blocked)):
        for row in rows_in:
            entry = model(schema, row, "index_invalid").model_dump(exclude_none=True)
            key = entry["id"], Version(entry["version"])
            if key in seen:
                raise StoreError("index_invalid", "同一索引包含重复的能力版本")
            seen.add(key)
            rows.append(_links(entry, base))
    return entries, blocked, incomplete


def read_index(data: bytes, base: str) -> list[dict]:
    return _read_snapshot(data, base)[0]


def _last_success(row):
    # Legacy ready rows have a verified time; legacy error rows only record the last attempt.
    return row.get("last_successful_at") or (row.get("last_refreshed_at") if row["status"] == "ready" else None)


def _has_snapshot(row):
    return bool(_last_success(row) or row["entries"] or row.get("unavailable_entries"))


def _display_status(row):
    return "stale" if row["status"] == "error" and _has_snapshot(row) else row["status"]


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

    def ensure_builtin_sources(self, user):
        """Seed or migrate once per user, without network requests or replacing existing rows."""
        with self.state.db() as db:
            if _defaults_version(db, user) >= _DEFAULTS_VERSION:
                return
        with self.state.db(write=True) as db:
            version = _defaults_version(db, user)
            if version >= _DEFAULTS_VERSION:
                return
            if not db.execute("SELECT 1 FROM pragma_table_info('source_defaults') WHERE name='version'").fetchone():
                db.execute("ALTER TABLE source_defaults ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
            sources = self._sources(db, user)
            urls = {row["url"] for row in sources}
            ids = {row["id"] for row in sources}
            community = [row for row in sources if row["id"] in _COMMUNITY_IDS]
            for builtin in BUILTIN_SOURCES:
                if builtin["url"] in urls or len(sources) >= MAX_SOURCES:
                    continue
                key = source_key(builtin["url"])
                if key in ids:
                    continue
                # 旧版曾分别只提供 Raw 或仓库入口。仅补已有社区源的另一条通道，
                # 不恢复已移除的市场或社区源，也不借新通道绕过禁用状态。
                if version == 1 and (key not in _COMMUNITY_IDS or not community):
                    continue
                enabled = key not in _COMMUNITY_IDS or not community or any(row["enabled"] for row in community)
                value = source_input(builtin["name"], builtin["url"], enabled)
                row = {**value, "id": key, "revision": uuid4().hex, "entries": [], "status": "pending"}
                db.execute("INSERT INTO sources VALUES (?,?,?)", (user, key, dumps(row)))
                sources.append(row)
                urls.add(value["url"])
                ids.add(key)
            db.execute(
                "INSERT INTO source_defaults (user,version) VALUES (?,?) "
                "ON CONFLICT(user) DO UPDATE SET version=excluded.version", (user, _DEFAULTS_VERSION)
            )

    def sources(self, user):
        self.ensure_builtin_sources(user)
        with self.state.db() as db:
            return {"sources": [self.public_source(row) for row in self._sources(db, user)]}

    @staticmethod
    def public_source(row):
        ids = {entry["id"] for entry in row["entries"]}
        blocked = row.get("unavailable_entries", [])
        return {**{k: row[k] for k in ("id", "name", "url", "kind", "enabled", "last_error", "last_refreshed_at") if k in row},
                "status": _display_status(row), "has_snapshot": _has_snapshot(row),
                "last_attempted_at": row.get("last_attempted_at") or row.get("last_refreshed_at"),
                "last_successful_at": _last_success(row),
                "partial": bool(row.get("incomplete") or blocked),
                "package_count": len(ids | {entry["id"] for entry in blocked})}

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
                if db.execute("SELECT 1 FROM package_bindings WHERE owner=? AND source=? LIMIT 1", (user, old["id"])).fetchone():
                    raise StoreError("source_conflict", "已有安装记录的源不能更换网址；请新增索引源", 409)
                db.execute("DELETE FROM sources WHERE user=? AND id=?", (user, old["id"]))
            if any(row["id"] == key and row["id"] != source_id for row in sources):
                raise StoreError("source_conflict", "此索引地址已配置", 409)
            row = {**(old or {}), **value, "id": key, "revision": uuid4().hex}
            if changed:
                row = {**value, "id": key, "revision": row["revision"], "entries": [], "status": "pending"}
            db.execute("INSERT INTO sources VALUES (?,?,?) ON CONFLICT (user,id) DO UPDATE SET value=excluded.value",
                       (user, key, dumps(row)))
        if value["enabled"] and (changed or (old is not None and not old["enabled"])):
            self.refresh(user, key)
        return {"ok": True}

    def remove_source(self, user, source_id):
        with self.state.db(write=True) as db:
            self.source(db, user, source_id)
            db.execute("DELETE FROM sources WHERE user=? AND id=?", (user, source_id))
        return {"ok": True}

    def refresh(self, user, source_id, *, force=True, report=False):
        def result(outcome, row=None, error=None):
            return {"source_id": source_id, "outcome": outcome,
                    **({"source": self.public_source(row)} if row is not None else {}),
                    **({"error": error} if error else {})}

        with self.state.db(write=True) as db:
            try:
                source = self.source(db, user, source_id)
            except StoreError as exc:
                if exc.code != "source_not_found":
                    raise
                return result("changed")
            if not source["enabled"]:
                return result("skipped", source)
            time = datetime.now(timezone.utc)
            lease_cutoff = (time - REFRESH_LEASE).isoformat()
            if source.get("refresh_started_at", "") > lease_cutoff:
                return result("in_progress", source)
            last_attempt = source.get("last_attempted_at") or source.get("last_refreshed_at") or ""
            if not force and (last_attempt > (time - REFRESH_COOLDOWN).isoformat()
                              or (_last_success(source) or "") > (time - REFRESH_TTL).isoformat()):
                return result("skipped", source)
            active = db.execute(
                "SELECT count(*) FROM sources WHERE user=? AND json_extract(value,'$.refresh_started_at')>?",
                (user, lease_cutoff),
            ).fetchone()[0]
            if active >= REFRESH_CONCURRENCY:
                return result("busy", source)
            owner = uuid4().hex
            started = time.isoformat()
            successful = _last_success(source)
            source.update(refresh_owner=owner, refresh_started_at=started, last_attempted_at=started)
            if successful:
                source["last_successful_at"] = successful
            db.execute("UPDATE sources SET value=? WHERE user=? AND id=?", (dumps(source), user, source_id))

        error = None
        try:
            url, kind = network.index_request(source["url"])
            raw, final = network.fetch(url, INDEX_MAX, size_code="index_invalid", source_url=source["url"])
            if kind == "github":
                repo_path = url.split("/repos/", 1)[1].split("/contents/", 1)[0]
                final = f"https://raw.githubusercontent.com/{repo_path}/HEAD/kemo-index.json"
            entries, blocked, incomplete = _read_snapshot(raw, final)
            source.update(entries=entries, unavailable_entries=blocked, status="ready", incomplete=incomplete,
                          last_successful_at=now())
            source.pop("last_error", None)
        except StoreError as exc:
            error = exc
            source.update(status="error", last_error=str(exc))
        source["last_refreshed_at"] = source["last_attempted_at"] = now()
        with self.state.db(write=True) as db:
            row = db.execute("SELECT value FROM sources WHERE user=? AND id=?", (user, source_id)).fetchone()
            current = json.loads(row["value"]) if row else None
            if current is None or current.get("refresh_owner") != owner:
                return result("changed", current)
            if current["revision"] != source["revision"]:
                current.pop("refresh_started_at")
                current.pop("refresh_owner")
                db.execute("UPDATE sources SET value=? WHERE user=? AND id=?", (dumps(current), user, source_id))
                return result("changed", current)
            source.pop("refresh_started_at")
            source.pop("refresh_owner")
            db.execute("UPDATE sources SET value=? WHERE user=? AND id=?", (dumps(source), user, source_id))
        if error:
            if report:
                raise error
            return result("failed", source, str(error))
        return result("refreshed", source)

    def refresh_sources(self, user, *, force):
        self.ensure_builtin_sources(user)
        with self.state.db() as db:
            ids = [row["id"] for row in self._sources(db, user) if row["enabled"]]
        with ThreadPoolExecutor(max_workers=REFRESH_CONCURRENCY) as pool:
            results = list(pool.map(lambda source_id: self.refresh(user, source_id, force=force), ids))
        return {"results": results}

    def candidates(self, source, package_id, *, available_only=False):
        entries = source["entries"] if available_only else (*source["entries"], *source.get("unavailable_entries", []))
        return sorted((row for row in entries if row["id"] == package_id),
                      key=lambda row: Version(row["version"]), reverse=True)

    def best(self, rows, version=None):
        if not rows:
            return None
        current = self.version if version is None else version
        matches = [row for row in rows if compatible(row, current)]
        return next((row for row in matches if "sha256" in row), (matches or rows)[0])

    def _public(self, source, row, binding, version):
        value = {key: item for key, item in row.items() if key not in {"sha256", "package_url", "description"}}
        value.update(source_id=source["id"], source_name=source["name"],
                     source_trust="third_party", compatible=compatible(row, version))
        if source["status"] != "ready" or not source["enabled"] or "sha256" not in row:
            value["status"] = "unavailable"
        elif binding and binding["status"] != "uninstalled" and not row.get("method"):
            value["status"] = ("update_available" if value["compatible"]
                               and Version(row["version"]) > Version(binding["version"])
                               else "installed")
        return value

    def source_package_state(self, origin, package_id):
        if not origin or not origin["enabled"] or origin["status"] != "ready":
            return "unavailable"
        if self.candidates(origin, package_id, available_only=True):
            return "listed"
        if origin.get("incomplete") or self.candidates(origin, package_id):
            return "unavailable"
        return "unlisted"

    def _inventory(self, db, user):
        result = {}
        for binding in bindings.ordered(bindings.visible(db, user)):
            if bindings.live(binding):
                result.setdefault((binding["source_id"], binding["package_id"]), binding)
        return result

    def catalog(self, user, *, q, kinds, sort, source, only_compatible, page, page_size, tags=()):
        wanted = {value for value in kinds.split(",") if value}
        if not wanted <= set(SCOPES) or sort not in {"relevance", "updated", "downloads", "name"}:
            raise StoreError("invalid_request", "筛选或排序参数无效")
        try:
            wanted_tags = set(normalize_tags(list(tags)))
        except ValueError as exc:
            raise StoreError("invalid_request", str(exc)) from None
        self.ensure_builtin_sources(user)
        version = self.version
        words = q.casefold().split()
        results, errors, available_tags = [], [], set()
        with self.state.db() as db:
            installed = self._inventory(db, user)
            favorites = {tuple(row) for row in db.execute("SELECT source,package FROM favorites WHERE user=?", (user,))}
            mirrors = {}
            for origin in self._sources(db, user):
                if not origin["enabled"]:
                    continue
                state = self.public_source(origin)
                if state.get("last_error") or state["partial"]:
                    errors.append({"source_id": origin["id"], "source_name": origin["name"], "status": state["status"],
                                   "message": state.get("last_error") or "发布索引中有部分来源或能力暂不可用。"})
                if source and source != "third_party":
                    continue
                packages = {}
                for entry in (*origin["entries"], *origin.get("unavailable_entries", [])):
                    packages.setdefault(entry["id"], []).append(entry)
                for key, versions in packages.items():
                    entry = self.best(sorted(versions, key=lambda e: Version(e["version"]), reverse=True), version)
                    if entry is None:
                        continue
                    row = self._public(origin, entry, installed.get((origin["id"], key)), version)
                    available_tags.update(row["tags"])
                    if ((only_compatible and not row["compatible"]) or not wanted <= {row["primary_kind"], *row["kinds"]}
                            or not wanted_tags <= set(row["tags"])):
                        continue
                    haystack = " ".join((row["name"], row["summary"], row.get("developer", {}).get("name", ""),
                                         key, *row["tags"])).casefold()
                    if not all(word in haystack for word in words):
                        continue
                    if origin["id"] not in _COMMUNITY_IDS:
                        results.append(row)
                        continue
                    # 只合并两个社区镜像中的相同发布，不跨来源迁移安装或收藏。
                    release = (key, Version(entry["version"]), entry.get("sha256"))
                    identity = (origin["id"], key)
                    rank = (identity in installed, row.get("status") != "unavailable", identity in favorites)
                    if release not in mirrors or rank > mirrors[release][0]:
                        mirrors[release] = (rank, row)
        results.extend(row for _, row in mirrors.values())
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
            binding = self._inventory(db, user).get((source_id, package_id))
            bound_scopes = [row["scope"] for row in db.execute(
                """SELECT scope FROM package_bindings WHERE source=? AND package=? AND active=1
                AND (scope!='user' OR subject=?) ORDER BY scope""", (source_id, package_id, user)
            )]
        versions = self.candidates(origin, package_id)
        current = self.version
        row = self.best(versions, current)
        if row is None:
            if self.source_package_state(origin, package_id) == "unavailable":
                raise StoreError("source_unavailable", "索引源暂不可用，请先刷新", 409)
            raise StoreError("package_not_found", "索引未收录此能力", 404)
        result = {"package": self._public(origin, row, binding, current), "bound_scopes": bound_scopes,
                   "versions": [self._public(origin, entry, binding, current) for entry in versions],
                  "network_domains": row["network_domains"], "data_policy": "卸载默认保留配置和用户数据。"}
        if "description" in row:
            result["description"] = row["description"]
        return result

    def get_entry(self, user, source_id, package_id, *, version=None, installable=False):
        with self.state.db() as db:
            origin = self.source(db, user, source_id)
        if not origin["enabled"] or origin["status"] != "ready":
            raise StoreError("source_unavailable", "请先启用并刷新索引源", 409)
        rows = self.candidates(origin, package_id, available_only=True)
        if installable:
            rows = [row for row in rows if not row.get("method")]
        row = next((row for row in rows if row["version"] == version), None) if version else self.best(rows)
        if not row:
            if origin.get("incomplete") or any(
                "sha256" not in entry and (version is None or entry["version"] == version)
                for entry in self.candidates(origin, package_id)
            ):
                raise StoreError("source_unavailable", "该能力暂不可从发布索引获取", 409)
            raise StoreError("package_not_found", "索引未收录此能力版本", 404)
        if not compatible(row, self.version):
            raise StoreError("incompatible_version", "安装包不兼容当前 Kemo 版本", 409)
        return origin, row

    def favorites(self, user):
        version = self.version
        with self.state.db() as db:
            origins = {row["id"]: row for row in self._sources(db, user)}
            bindings = self._inventory(db, user)
            result = []
            for entry in db.execute("SELECT source,package FROM favorites WHERE user=? ORDER BY rowid", (user,)):
                source_id, package_id = entry["source"], entry["package"]
                origin = origins.get(source_id)
                row = self.best(self.candidates(origin, package_id), version) if origin else None
                value = {"source_id": source_id, "package_id": package_id,
                         "source_state": self.source_package_state(origin, package_id)}
                if row:
                    value["package"] = self._public(origin, row, bindings.get((source_id, package_id)), version)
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
