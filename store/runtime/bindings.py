"""Durable package bindings, releases and physical resource ownership."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, TypeGuard
from uuid import uuid4

from packaging.utils import canonicalize_version
from run.extensions import ModuleRuntimeCancelled, ModuleRuntimeTimeout, module_execution_lock

from .contracts import StoreError, dumps, now

_SCHEMA = (
    """CREATE TABLE package_releases (
        source TEXT NOT NULL, package TEXT NOT NULL, version TEXT NOT NULL,
        sha256 TEXT NOT NULL, manifest_digest TEXT,
        PRIMARY KEY(source,package,version)
    )""",
    """CREATE TABLE package_bindings (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, source TEXT NOT NULL, package TEXT NOT NULL,
        scope TEXT NOT NULL, subject TEXT NOT NULL, revision INTEGER NOT NULL,
        active INTEGER NOT NULL, value TEXT NOT NULL,
        CHECK ((scope='user' AND subject!='') OR (scope IN ('shared','global') AND subject=''))
    )""",
    """CREATE UNIQUE INDEX package_live_scope ON package_bindings(source,package,scope,subject) WHERE active=1""",
    """CREATE TABLE package_resources (target TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    """CREATE TABLE package_materializations (
        binding TEXT NOT NULL REFERENCES package_bindings(id),
        target TEXT NOT NULL REFERENCES package_resources(target),
        subject TEXT NOT NULL,
        PRIMARY KEY(binding,target)
    )""",
    """CREATE INDEX package_materialized_target ON package_materializations(target)""",
    """CREATE TABLE package_references (
        run TEXT NOT NULL, binding TEXT NOT NULL REFERENCES package_bindings(id),
        user TEXT NOT NULL, source TEXT NOT NULL, session TEXT NOT NULL, integration TEXT NOT NULL,
        task TEXT NOT NULL, owner_pid INTEGER NOT NULL, owner_started TEXT NOT NULL,
        snapshot TEXT NOT NULL, targets TEXT NOT NULL, acquired_at TEXT NOT NULL,
        engine_started INTEGER NOT NULL DEFAULT 0, worker_finished INTEGER NOT NULL DEFAULT 0,
        released_at TEXT, PRIMARY KEY(run,binding)
    )""",
    """CREATE INDEX package_reference_live ON package_references(run) WHERE released_at IS NULL""",
)

_ORDER = {"user": 0, "shared": 1, "global": 2}


def live(row: dict[str, Any] | None) -> TypeGuard[dict[str, Any]]:
    return row is not None and row["status"] != "uninstalled"


def subject(scope, user):
    return user if scope == "user" else ""


def _release_key(source, package, version):
    return source, package, canonicalize_version(version)


def release(db, source, package, version, checksum, manifest_digest=None, *, record=False):
    key = _release_key(source, package, version)
    previous = db.execute(
        "SELECT sha256,manifest_digest FROM package_releases WHERE source=? AND package=? AND version=?", key
    ).fetchone()
    if previous and (previous["sha256"] != checksum or (
        manifest_digest and previous["manifest_digest"] not in (None, manifest_digest)
    )):
        raise StoreError("release_conflict", "同一来源的同一版本已有不同摘要，请发布新版本", 409)
    if record:
        db.execute(
            """INSERT INTO package_releases VALUES (?,?,?,?,?)
            ON CONFLICT(source,package,version) DO UPDATE SET manifest_digest=coalesce(
                package_releases.manifest_digest,excluded.manifest_digest)""",
            (*key, checksum, manifest_digest),
        )
    return previous["manifest_digest"] if previous else None


def _decode(db, row) -> dict[str, Any]:
    components = [json.loads(item["value"]) for item in db.execute(
        """SELECT r.value FROM package_materializations m JOIN package_resources r USING(target)
           WHERE m.binding=? ORDER BY m.rowid""", (row["id"],)
    )]
    return {**json.loads(row["value"]), "id": row["id"], "user": row["owner"], "source_id": row["source"],
            "package_id": row["package"], "binding_scope": row["scope"], "bound_user": row["subject"] or None,
            "revision": row["revision"], "components": components}


def get(db, user, *, binding_id=None, source=None, package=None, scope="user", manage=False):
    if binding_id is not None:
        clause = "owner=?" if manage else "(scope!='user' OR subject=?)"
        row = db.execute(f"SELECT * FROM package_bindings WHERE id=? AND {clause}", (binding_id, user)).fetchone()
    else:
        row = db.execute(
            """SELECT * FROM package_bindings WHERE source=? AND package=? AND scope=? AND subject=?
               ORDER BY active DESC, rowid DESC LIMIT 1""", (source, package, scope, subject(scope, user))
        ).fetchone()
        if manage and row and row["owner"] != user:
            return None
    return _decode(db, row) if row is not None else None


def visible(db, user):
    rows = db.execute("SELECT * FROM package_bindings WHERE scope!='user' OR subject=? ORDER BY rowid", (user,))
    return [_decode(db, row) for row in rows]


def ordered(rows):
    return sorted(rows, key=lambda row: (_ORDER[row["binding_scope"]], row["id"]))


def for_user(row, user):
    return [item for item in row["components"] if item["scope"] != "user" or item["subject_user"] == user]


def overlaps(a, b):
    return not a or not b or a == b or a.startswith(b + "/") or b.startswith(a + "/")


def interrupted(db, source, package, targets):
    paths = {path.casefold() for path in targets}
    for row in db.execute("""SELECT value FROM tasks WHERE status IN ('rollback_failed','interrupted_unknown')
        OR (status IN ('installing','verifying') AND coalesce(json_extract(value,'$.committed'),0)=0)"""):
        task = json.loads(row["value"])
        if (task["source_id"], task["package_id"]) == (source, package):
            return True
        for item in task.get("components", []) + task.get("previous_components", []):
            if any(overlaps(path, item["target"].casefold()) for path in paths):
                return True
    return False


@contextmanager
def gate(state, *, cancel_event=None, timeout: float = 15):
    from .state import guarded

    directory = guarded(state.directory, "resource-gate")
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with module_execution_lock(directory, timeout=timeout, cancel_event=cancel_event):
            if cancel_event is not None and cancel_event.is_set():
                raise ModuleRuntimeCancelled("市场资源操作已取消")
            yield
    except ModuleRuntimeTimeout as exc:
        raise StoreError("resource_busy", "市场资源正在变更，请稍后再试", 409) from exc
    except ModuleRuntimeCancelled as exc:
        raise StoreError("cancelled", "等待市场资源时收到停止请求", 409) from exc


def check_occupancy(state, db, targets, *, binding_id=None):
    from .references import execution_state

    paths = {path.casefold() for path in targets}
    seen = set()
    for row in db.execute("SELECT * FROM package_references WHERE released_at IS NULL"):
        if (row["binding"] == binding_id or any(overlaps(a, b) for a in paths for b in json.loads(row["targets"]))
                ) and row["run"] not in seen:
            if execution_state(state, row) != "exited":
                raise StoreError("resource_occupied", "能力包仍被运行占用，等待实际执行退出后再操作", 409)
            seen.add(row["run"])


@contextmanager
def manual_change(root, *targets):
    """Keep manual replacement and deletion out of market-owned paths."""
    from .state import State

    state = State(root)
    resolved = [path.resolve() for path in targets]
    paths = ["" if path == state.root else path.relative_to(state.root).as_posix().casefold()
             for path in resolved if path.is_relative_to(state.root)]
    if not paths:
        yield
        return
    if not (state.directory / "market.sqlite3").is_file():
        yield
        return
    with gate(state):
        with state.db() as db:
            check_occupancy(state, db, paths)
            if any(overlaps(path, row[0]) for row in db.execute("SELECT target FROM package_resources") for path in paths):
                raise StoreError("resource_managed", "该组件由能力市场维护，请在已安装页操作", 409)
        yield


def owners(db, *, exclude=None):
    result = {}
    for row in db.execute(
        """SELECT r.*,m.binding FROM package_resources r JOIN package_materializations m USING(target)
           WHERE m.binding IS NOT ?""", (exclude,)
    ):
        result[row["target"]] = json.loads(row["value"])
    return result


def retained(db, source, package):
    own, other = set(), set()
    for row in db.execute("SELECT owner,source,package,value FROM package_bindings"):
        paths = own if (row["source"], row["package"]) == (source, package) else other
        paths.update(path.casefold() for path in json.loads(row["value"]).get("retained_targets", []))
    return own - other, other


def shared_config(db, task, *, exclude):
    for row in db.execute(
        "SELECT owner,value FROM package_bindings WHERE source=? AND package=? AND id IS NOT ? AND active=1",
        (task["source_id"], task["package_id"], exclude),
    ):
        value = json.loads(row["value"])
        if task["user"] in value.get("configured_users", [row["owner"]]):
            return True
    return False


def same_component(a, b):
    return all(a.get(key) == b.get(key) for key in ("target", "kind", "scope", "name", "files", "seeds", "machine_id"))


def save(db, binding, components):
    ident, user, scope = (binding[key] for key in ("id", "user", "binding_scope"))
    fields = {"id", "user", "binding_scope", "bound_user", "revision", "source_id", "package_id", "components"}
    db.execute(
        """INSERT INTO package_bindings VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,active=excluded.active,value=excluded.value""",
        (ident, user, binding["source_id"], binding["package_id"], scope, subject(scope, user),
         binding["revision"], int(live(binding)), dumps({k: v for k, v in binding.items() if k not in fields})),
    )
    db.execute("DELETE FROM package_materializations WHERE binding=?", (ident,))
    for original in components:
        item = dict(original)
        item.setdefault("subject_user", user if item["scope"] == "user" else "")
        key = item["target"].casefold()
        row = db.execute("SELECT value FROM package_resources WHERE target=?", (key,)).fetchone()
        if row and not same_component(json.loads(row["value"]), item) and db.execute(
            "SELECT 1 FROM package_materializations WHERE target=? LIMIT 1", (key,)
        ).fetchone():
            raise StoreError("resource_conflict", "同路径组件仍被其他绑定使用，不能替换", 409)
        db.execute("INSERT INTO package_resources VALUES (?,?) ON CONFLICT(target) DO UPDATE SET value=excluded.value",
                   (key, dumps(item)))
        db.execute("INSERT INTO package_materializations VALUES (?,?,?)", (ident, key, item["subject_user"]))
    db.execute("DELETE FROM package_resources WHERE NOT EXISTS (SELECT 1 FROM package_materializations m WHERE m.target=package_resources.target)")


def _migrated(db):
    marker = db.execute("SELECT value FROM metrics WHERE name='package_schema'").fetchone()
    if marker is not None and marker[0] != "2":
        raise StoreError("migration_required", "能力市场数据库版本与当前框架不兼容", 409)
    return marker is not None


def migrate(db, root: Path, path: Path):
    if _migrated(db):
        return
    db.execute("BEGIN IMMEDIATE")
    if _migrated(db):
        db.commit()
        return
    if db.execute("SELECT 1 FROM tasks WHERE status IN ('queued','preparing','installing','verifying','deploying') LIMIT 1").fetchone():
        raise StoreError("migration_required", "请用原版本排空市场任务，再迁移安装绑定", 409)
    old = list(db.execute("SELECT * FROM bindings ORDER BY rowid"))
    if old:
        # A separate reader can take a consistent backup while this writer owns
        # the reservation and has not changed the schema.
        backup = path.with_name("market-before-bindings-v2-" + uuid4().hex[:12] + ".sqlite3")
        fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(path, timeout=15)) as source, closing(sqlite3.connect(backup)) as dest:
            source.backup(dest)
    for statement in _SCHEMA:
        db.execute(statement)
    if old:
        from .installer import inventory
        from .packages import cached_package, release_manifest
        from .state import State

        state = State(root)
        for record in old:
            binding = json.loads(record["value"])
            user, source, package = (record[key] for key in ("user", "source", "package"))
            manifest = None
            try:
                manifest, compatibility = release_manifest(cached_package(state, binding["package_sha256"]))
                binding["compatibility"] = compatibility
            except StoreError:
                pass  # Cache absence does not erase an existing installation.
            release(db, source, package, binding["version"], binding["package_sha256"], manifest, record=True)
            binding.update(id=record["id"], user=user, source_id=source, package_id=package,
                           binding_scope="user", revision=1, manifest_digest=manifest,
                           initialized_users=[user], configured_users=[user], needs_user_setup=False)
            if live(binding) and not inventory(root, binding)[0]:
                binding["status"] = "broken"
            save(db, binding, binding["components"] if live(binding) else [])
        if {row["id"] for row in old} != {row[0] for row in db.execute("SELECT id FROM package_bindings")}:
            raise StoreError("migration_required", "旧安装绑定没有完整迁入，未切换市场数据库", 409)
    # Old confirmations lack the new scope and revision contract.
    db.execute("DELETE FROM previews WHERE json_extract(value,'$.action') IN ('install','update','uninstall','repair')")
    db.execute("INSERT INTO metrics VALUES ('package_schema','2')")
    db.commit()
