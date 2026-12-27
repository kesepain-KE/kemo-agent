"""Build a verified compact copy. Never upgrade the supplied file or replace a live DB."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile

from run.cards import usage
from run.cards.diagnostics import (
    FIELD, REFERENCE, iter_request_diagnostics, read_diagnostic_records, separate_diagnostics,
)
from run.cards.models import json_text, utc_now
from run.cards.schema import READABLE_SCHEMA_VERSIONS, REQUIRED, SCHEMA_VERSION, add_storage_schema, storage_incomplete
from run.infra import SchemaMigrationError, backup_database, load_simple


def _check(db):
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise SchemaMigrationError("历史副本未通过完整性校验")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise SchemaMigrationError("历史副本未通过外键校验")
    db.execute("INSERT INTO card_text_fts(card_text_fts,rank) VALUES('integrity-check',1)")
    if db.execute(
        "SELECT 1 FROM card_request_diagnostics d JOIN card_integrations i USING(integration_id) "
        "WHERE json_type(i.record_json,?) IS NOT 'text' LIMIT 1", ("$." + REFERENCE,),
    ).fetchone():
        raise SchemaMigrationError("历史副本含未绑定的诊断块")


def _logical_digest(db):
    """Hash logical rows in rowid order, including FTS anchors and native replay."""
    result = hashlib.sha256()

    def feed(value):
        result.update(json_text(value).encode("utf-8"))
        result.update(b"\n")

    with usage.projections(db) as projection:
        for table in REQUIRED:
            _feed_table(projection if table in usage.REQUIRED else db, table, feed)
    return result.digest()


def _feed_table(db, table, feed):
    if table in ("card_text_fts", "card_request_diagnostics"):
        return
    feed(table)
    for row in db.execute(f'SELECT rowid AS _rowid_,* FROM "{table}" ORDER BY rowid'):
        record = dict(row)
        if table == "context_cards" and record.pop("view_uses_raw", 0):
            record["view_payload"] = record["raw_payload"]
        if table == "usage_events":
            for column in usage.ATTRIBUTION_FIELDS:
                record.setdefault(column, "")
        if table == "card_integrations":
            head = json.loads(record.pop("record_json"))
            if REFERENCE in head or FIELD in head:
                rows = read_diagnostic_records(db, record["integration_id"], head)
                head.pop(REFERENCE, None)
                head.pop(FIELD, None)
                feed(len(rows))
                for diagnostic in iter_request_diagnostics(rows):
                    feed(diagnostic)
            record["record_json"] = head
        feed(record)


def _closed_ids(db):
    # Finish each bounded SELECT before modifying rows in the same table.
    last = None
    while True:
        query = "SELECT rowid,integration_id FROM card_integrations WHERE response_closed=1"
        if last is not None:
            query += " AND rowid>?"
        page = db.execute(query + " ORDER BY rowid LIMIT 128", () if last is None else (last,)).fetchall()
        if not page:
            return
        last = page[-1][0]
        for _, identity in page:
            yield identity


def _compact(db):
    changed = db.execute(
        "UPDATE context_cards SET view_payload='null',view_uses_raw=1 "
        "WHERE view_uses_raw=0 AND view_kind=raw_kind AND view_payload=raw_payload",
    ).rowcount
    groups = 0
    for identity in _closed_ids(db):
        head = json.loads(db.execute(
            "SELECT record_json FROM card_integrations WHERE integration_id=?", (identity,),
        ).fetchone()[0])
        if REFERENCE in head or not head.get(FIELD):
            continue
        head, block = separate_diagnostics(identity, head)
        if block is None:
            continue
        block.insert(db)
        db.execute("UPDATE card_integrations SET record_json=? WHERE integration_id=?",
                   (json_text(head), identity))
        groups += 1
    return changed, groups


def _require_space(folder: Path, size: int) -> None:
    # A lower bound, not a reservation: writes can still fail after this check.
    available = shutil.disk_usage(folder).free
    required = size + 16 * 1024 * 1024
    if available < required:
        raise SchemaMigrationError(f"副本输出卷空间不足：预计需要 {required} 字节，可用 {available} 字节")


def _build(staged: Path) -> tuple[Path, dict]:
    compacted = staged.with_name("compact.sqlite3")
    _require_space(staged.parent, staged.stat().st_size)
    with closing(sqlite3.connect(staged)) as db:
        db.row_factory = sqlite3.Row
        load_simple(db)
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in READABLE_SCHEMA_VERSIONS:
            raise SchemaMigrationError("副本工具只接受 CardStream v9、v10、v11、v12 或 v13 数据库")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        # This file is an unpublished, exclusive copy. Never alter the source journal.
        db.execute("PRAGMA journal_mode=DELETE")
        with db:
            db.execute("BEGIN IMMEDIATE")
            if version < SCHEMA_VERSION:
                add_storage_schema(db)
                if version < 11:
                    usage.backfill(db, db)
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if storage_incomplete(db):
                raise SchemaMigrationError("历史副本缺少必要结构")
            for table in db.execute("PRAGMA main.table_list"):
                if table["type"] in ("table", "virtual") and not table["name"].startswith("sqlite_"):
                    if table["name"] not in REQUIRED or table["wr"]:
                        raise SchemaMigrationError("历史副本含未纳入行号校验的表，拒绝整理")
            _check(db)
            before = _logical_digest(db)
            watermark = dict(db.execute(
                "SELECT count(*) AS sessions,coalesce(sum(last_seq),0) AS seq_total,"
                "coalesce(sum(view_epoch),0) AS view_epoch_total FROM card_sessions"
            ).fetchone())
            cards, groups = _compact(db)
        # Keep the full-size rebuild on the selected output volume, not the OS temp volume.
        _require_space(staged.parent, staged.stat().st_size)
        db.execute("VACUUM INTO ?", (str(compacted),))
    with closing(sqlite3.connect(compacted)) as db:
        db.row_factory = sqlite3.Row
        load_simple(db)
        if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise SchemaMigrationError("整理后副本版本不一致")
        with db:
            _check(db)
            if _logical_digest(db) != before:
                raise SchemaMigrationError("历史副本逻辑内容、行号或诊断不一致，拒绝发布")
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() != "wal":
            raise SchemaMigrationError("无法恢复副本 WAL 模式")
    return compacted, {"source_version": version, "target_version": SCHEMA_VERSION,
                       "shared_views": cards, "separated_groups": groups,
                       "snapshot_watermark": watermark, "logical_sha256": before.hex()}


def _identity(source: Path) -> dict:
    stat = source.stat()
    if source.is_symlink() or not stat.st_ino:
        raise SchemaMigrationError("无法确认历史源库文件身份")
    return {"path": str(source.resolve()), "device": str(stat.st_dev), "file_id": str(stat.st_ino)}


def compact_history_copy(source: Path, output: Path, *, final: bool = False) -> dict:
    """Copy a snapshot, or verify a stopped source against it. Never switch databases."""
    if not source.is_file() or source.is_symlink() or output.suffix != ".sqlite3":
        raise ValueError("指定已有历史库和一个全新的 .sqlite3 副本文件名")
    if not output.parent.is_dir():
        raise ValueError("请先准备独立的副本目录")

    def check_target():
        if any(os.path.lexists(str(output) + ext) for ext in ("", "-wal", "-shm", "-journal")):
            raise FileExistsError("副本目标或其 SQLite 边车文件已存在，拒绝覆盖")

    check_target()
    identity = _identity(source)
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as reader, \
            tempfile.TemporaryDirectory(prefix=".kemo-copy-", dir=output.parent) as folder:
        # data_version is comparable only within this one connection. Do not pin a
        # read transaction across the build: ordinary snapshots allow live writers.
        started = utc_now()
        initial = reader.execute("PRAGMA data_version").fetchone()[0]
        pages = reader.execute("PRAGMA page_count").fetchone()[0]
        page_size = reader.execute("PRAGMA page_size").fetchone()[0]
        _require_space(output.parent, 2 * pages * page_size)
        staged = Path(folder) / "cards.sqlite3"
        backup_database(source, staged)
        backed_up = utc_now()
        original = staged.stat().st_size
        compacted, stats = _build(staged)
        with compacted.open("r+b") as stream:
            os.fsync(stream.fileno())
        source_digest = None
        if final:
            reader.row_factory = sqlite3.Row
            load_simple(reader)
            with reader:
                reader.execute("BEGIN")
                if reader.execute("PRAGMA data_version").fetchone()[0] != initial:
                    raise SchemaMigrationError("整理期间源库已变化，请停写后重新制作最终副本")
                source_digest = _logical_digest(reader).hex()
                if source_digest != stats["logical_sha256"]:
                    raise SchemaMigrationError("最终源库与整理副本逻辑摘要不一致，拒绝发布")
        if _identity(source) != identity:
            raise SchemaMigrationError("历史源库文件身份已变化，拒绝发布")
        latest = reader.execute("PRAGMA data_version").fetchone()[0]
        if final and latest != initial:
            raise SchemaMigrationError("核验期间源库已变化，请停写后重新制作最终副本")
        checked = utc_now()
        check_target()
        if os.name == "nt":
            compacted.rename(output)
        else:
            os.link(compacted, output)
        return {**stats, "snapshot_bytes": original, "output_bytes": output.stat().st_size,
                "mode": "final" if final else "snapshot", "source": identity,
                "started_at": started, "backed_up_at": backed_up, "checked_at": checked,
                "data_version_before": initial, "data_version_after": latest,
                "source_changed": initial != latest, "source_logical_sha256": source_digest}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="只生成经校验的历史库副本；不替换源库。")
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--final", action="store_true", help="仅用于已停写源库；重新核对源库逻辑摘要，检测到变化则拒绝发布")
    args = parser.parse_args()
    print(json.dumps(compact_history_copy(args.source, args.output, final=args.final), indent=2,
                     ensure_ascii=False))
