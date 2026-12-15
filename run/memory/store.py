"""SQLite primitives for per-user memory fragments.

The database is the only authoritative fragment store.  Human-readable hot
memory remains a derived view and can be rebuilt from these tables.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from stat import S_ISREG
import threading
from typing import Iterator

from run.config import user_dir
from run.infra import (
    SchemaMigrationError, backup_database, enable_wal, execute_schema, load_simple,
    schema_migration, schema_needs_repair,
)


MEMORY_DB_FILENAME = "memory.sqlite3"
MEMORY_DB_SCHEMA_VERSION = 5
_READY_DATABASES: set[str] = set()
_READY_DATABASES_LOCK = threading.Lock()


def database_path(root: Path, user: str) -> Path:
    return user_dir(user, root) / "improve" / MEMORY_DB_FILENAME


def _configure(database: sqlite3.Connection, *, initialize: bool = False) -> None:
    database.row_factory = sqlite3.Row
    load_simple(database)
    if initialize:
        enable_wal(database)
        database.execute("PRAGMA synchronous=NORMAL")
    database.execute("PRAGMA foreign_keys=ON")
    database.execute("PRAGMA busy_timeout=5000")


def _base_schema_requirements() -> dict[str, tuple[str, ...]]:
    required: dict[str, tuple[str, ...]] = {name: () for name in (
        "memory_meta", "memory_fragments", "memory_operations", "memory_skill_sources",
        "memory_generated_skills", "memory_important_sources",
    )}
    required["memory_weight_events"] = ("source",)
    required["memory_fragments"] = ("domain",)
    required["memory_text_fts"] = ("filename", "content")
    required["memory_work_items"] = ("lease_token", "lease_until")
    return required


def _ensure_schema(database: sqlite3.Connection) -> None:
    required = {**_base_schema_requirements(),
                "memory_source_state": ("fragment_id",),
                "memory_source_archives": ("fragment_id", "generation", "unassigned"),
                "memory_source_cards": ("fragment_id", "card_id", "seq", "raw_level"),
                "memory_fact_replacements": ("older_id", "newer_id", "older_text", "newer_hash")}
    with schema_migration(
        database, target=MEMORY_DB_SCHEMA_VERSION,
        meta_table="memory_meta", required=required,
    ) as previous:
        _initialize_schema(database)
        if previous < 4:
            database.execute("INSERT INTO memory_text_fts(memory_text_fts) VALUES('rebuild')")


def _initialize_schema(database: sqlite3.Connection) -> None:
    execute_schema(database,
        """
        CREATE TABLE IF NOT EXISTS memory_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS memory_fragments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL,
            filename_key TEXT NOT NULL UNIQUE,
            tier TEXT NOT NULL CHECK (
                tier IN ('seven_days', 'one_month', 'half_year', 'permanent')
            ),
            content TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            domain TEXT NOT NULL DEFAULT 'fact'
                CHECK (domain IN ('fact', 'relation', 'state')),
            weight INTEGER NOT NULL DEFAULT 0 CHECK (weight >= 0),
            created_at TEXT NOT NULL,
            content_updated_at TEXT NOT NULL,
            last_used_at TEXT,
            last_weight_date TEXT,
            tier_entered_at TEXT NOT NULL,
            expires_at TEXT,
            revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1)
        );
        CREATE INDEX IF NOT EXISTS idx_memory_fragments_tier_weight
            ON memory_fragments(tier, weight DESC, filename_key);
        CREATE INDEX IF NOT EXISTS idx_memory_fragments_expiry
            ON memory_fragments(tier, expires_at);
        CREATE INDEX IF NOT EXISTS idx_memory_fragments_updated
            ON memory_fragments(content_updated_at DESC);

        CREATE VIRTUAL TABLE IF NOT EXISTS memory_text_fts USING fts5(
            filename, content, content='memory_fragments', content_rowid='id',
            tokenize='simple 0'
        );
        CREATE TRIGGER IF NOT EXISTS memory_text_fts_insert AFTER INSERT ON memory_fragments BEGIN
            INSERT INTO memory_text_fts(rowid,filename,content)
            VALUES(new.id,new.filename,new.content);
        END;
        CREATE TRIGGER IF NOT EXISTS memory_text_fts_delete AFTER DELETE ON memory_fragments BEGIN
            INSERT INTO memory_text_fts(memory_text_fts,rowid,filename,content)
            VALUES('delete',old.id,old.filename,old.content);
        END;
        CREATE TRIGGER IF NOT EXISTS memory_text_fts_update
        AFTER UPDATE OF filename,content ON memory_fragments BEGIN
            INSERT INTO memory_text_fts(memory_text_fts,rowid,filename,content)
            VALUES('delete',old.id,old.filename,old.content);
            INSERT INTO memory_text_fts(rowid,filename,content)
            VALUES(new.id,new.filename,new.content);
        END;

        CREATE TABLE IF NOT EXISTS memory_weight_events (
            fragment_id INTEGER NOT NULL,
            evidence_date TEXT NOT NULL,
            reason TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'historical_migration',
            created_at TEXT NOT NULL,
            PRIMARY KEY (fragment_id, evidence_date),
            FOREIGN KEY (fragment_id) REFERENCES memory_fragments(id)
                ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS memory_operations (
            operation_id TEXT PRIMARY KEY,
            completed_at TEXT NOT NULL,
            result_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS memory_work_items (
            item_id INTEGER PRIMARY KEY AUTOINCREMENT,
            work_type TEXT NOT NULL CHECK (work_type IN ('candidate', 'archive', 'extraction', 'skill')),
            work_key TEXT NOT NULL UNIQUE,
            payload_json TEXT NOT NULL,
            source_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'completed')),
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            lease_token TEXT,
            lease_until TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_memory_work_items_status
            ON memory_work_items(work_type, status, item_id);
        CREATE TABLE IF NOT EXISTS memory_skill_sources (
            skill_name TEXT NOT NULL,
            fragment_id INTEGER NOT NULL,
            filename TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            PRIMARY KEY(skill_name, fragment_id)
        );
        CREATE TABLE IF NOT EXISTS memory_generated_skills (
            skill_name TEXT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'active',
            reason TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_memory_operations_completed
            ON memory_operations(completed_at DESC);

        CREATE TABLE IF NOT EXISTS memory_important_sources (
            fragment_id INTEGER PRIMARY KEY,
            content_hash TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (fragment_id) REFERENCES memory_fragments(id)
                ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS memory_source_state (
            fragment_id INTEGER PRIMARY KEY REFERENCES memory_fragments(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS memory_source_archives (
            fragment_id INTEGER NOT NULL REFERENCES memory_fragments(id) ON DELETE CASCADE,
            source TEXT NOT NULL,
            session_id TEXT NOT NULL,
            generation TEXT NOT NULL,
            archive_date TEXT NOT NULL,
            unassigned INTEGER NOT NULL DEFAULT 0 CHECK (unassigned IN (0, 1)),
            PRIMARY KEY (fragment_id, source, session_id, generation)
        );
        CREATE INDEX IF NOT EXISTS idx_memory_source_archive_identity
            ON memory_source_archives(source, session_id, generation);
        CREATE TABLE IF NOT EXISTS memory_source_cards (
            fragment_id INTEGER NOT NULL,
            source TEXT NOT NULL,
            session_id TEXT NOT NULL,
            generation TEXT NOT NULL,
            card_id TEXT NOT NULL,
            seq INTEGER NOT NULL CHECK (seq > 0),
            raw_kind TEXT NOT NULL,
            raw_level TEXT NOT NULL,
            evidence_date TEXT NOT NULL,
            CHECK ((raw_kind='user_text' AND raw_level IN ('initial', 'guidance'))
                OR (raw_kind='agent_text' AND raw_level IN ('interim', 'final'))),
            PRIMARY KEY (fragment_id, source, session_id, generation, card_id),
            FOREIGN KEY (fragment_id, source, session_id, generation)
                REFERENCES memory_source_archives(fragment_id, source, session_id, generation) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_memory_source_card_order
            ON memory_source_cards(fragment_id, source, session_id, generation, seq, card_id);

        CREATE TABLE IF NOT EXISTS memory_fact_replacements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            older_id INTEGER NOT NULL REFERENCES memory_fragments(id) ON DELETE CASCADE,
            older_text TEXT NOT NULL,
            older_card TEXT NOT NULL,
            newer_id INTEGER NOT NULL,
            newer_text TEXT NOT NULL,
            newer_hash TEXT NOT NULL,
            newer_card TEXT NOT NULL,
            scope TEXT NOT NULL,
            confirmed_at TEXT NOT NULL,
            CHECK(older_id != newer_id),
            UNIQUE(older_id, older_text)
        );
        CREATE INDEX IF NOT EXISTS idx_memory_replacements_successor
            ON memory_fact_replacements(newer_id);
        """
    )
    # The migration guard already serializes introspection and ALTER across processes.
    fragment_columns = {str(r["name"]) for r in database.execute(
        "PRAGMA table_info(memory_fragments)").fetchall()}
    if "domain" not in fragment_columns:
        database.execute(
            "ALTER TABLE memory_fragments ADD COLUMN domain TEXT NOT NULL DEFAULT 'fact' "
            "CHECK (domain IN ('fact', 'relation', 'state'))"
        )
    work_columns = {str(r["name"]) for r in database.execute(
        "PRAGMA table_info(memory_work_items)").fetchall()}
    for column in ("lease_token", "lease_until"):
        if column not in work_columns:
            database.execute(f"ALTER TABLE memory_work_items ADD COLUMN {column} TEXT")
    columns = {
        str(row["name"])
        for row in database.execute("PRAGMA table_info(memory_weight_events)").fetchall()
    }
    if "source" not in columns:
        database.execute(
            "ALTER TABLE memory_weight_events ADD COLUMN source TEXT NOT NULL DEFAULT 'historical_migration'"
        )


def _ensure_database(path: Path) -> None:
    key = str(path.resolve()).casefold()
    with _READY_DATABASES_LOCK:
        if key in _READY_DATABASES and path.is_file():
            return
        _READY_DATABASES.discard(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        database = sqlite3.connect(path, timeout=5.0)
        try:
            _configure(database)
            _ensure_schema(database)
            _configure(database, initialize=True)
            database.commit()
        finally:
            database.close()
        _READY_DATABASES.add(key)


@contextmanager
def connection(
    root: Path,
    user: str,
    *,
    write: bool = False,
) -> Iterator[sqlite3.Connection]:
    path = database_path(root, user)
    _ensure_database(path)
    database = sqlite3.connect(path, timeout=5.0, uri=True)
    try:
        _configure(database)
        if write:
            database.execute("BEGIN IMMEDIATE")
        else:
            database.execute("PRAGMA query_only=ON")
        yield database
        if write:
            database.commit()
    except BaseException:
        if write:
            database.rollback()
        raise
    finally:
        database.close()


@contextmanager
def inspect_database(root: Path, user: str, *, strict_path: bool = False) -> Iterator[sqlite3.Connection | None]:
    """Read an existing memory database without creating or migrating it."""
    path = database_path(root, user)
    if strict_path:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            yield None
            return
        if not (S_ISREG(mode) or S_ISREG(path.stat().st_mode)):
            raise OSError("记忆库路径不是普通文件")
    elif not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db


def memory_storage_status(root: Path, user: str) -> dict[str, int | str | None]:
    target = MEMORY_DB_SCHEMA_VERSION
    unavailable: dict[str, int | str | None] = {
        "target_schema": target, "current_schema": None, "state": "unavailable",
    }
    try:
        with inspect_database(root, user, strict_path=True) as db:
            if db is None:
                return {"target_schema": target, "current_schema": None, "state": "uninitialized"}
            row = db.execute("SELECT value FROM memory_meta WHERE key='schema_version'").fetchone()
            value = str(row[0]) if row is not None else ""
            if value.isascii() and value.isdecimal() and (current := int(value)) > 0:
                return {"target_schema": target, "current_schema": current, "state": "ready"}
    except (OSError, sqlite3.Error, ValueError):
        return unavailable
    return unavailable


def prepare_memory_v4(path: Path) -> Path:
    """Offline rollback: v5 is additive; leave its dormant tables and new fragments intact."""
    path = path.resolve(strict=True)
    if path.name != MEMORY_DB_FILENAME or not path.is_file():
        raise ValueError("请指定一个现有的 memory.sqlite3")
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5.0)) as db:
        _configure(db)
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM memory_meta WHERE key='schema_version'").fetchone()
            if row is None or row[0] != "5" or schema_needs_repair(db, _base_schema_requirements()):
                raise SchemaMigrationError("只有基础结构完整的 v5 记忆库可以准备回退到 v4")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
            backup = backup_database(path, path.with_name(f"{path.name}.bak.before-v4.{stamp}"))
            db.execute("UPDATE memory_meta SET value='4' WHERE key='schema_version'")
    return backup
