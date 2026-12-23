"""Internal mixin for the SQLite memory store."""

from __future__ import annotations

import threading

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from run.memory.sqlite import SqliteMemoryStore

from datetime import datetime
from pathlib import Path
import sqlite3
from typing import Any

import run.memory.clock as clock
import run.memory.rules as rules
import run.memory.validation as validation
from run.memory.sqlite_important import mark_important_source
from run.memory.store import connection
from run.memory.sources import (
    had_history_sources, inherit_source_archives, split_source_archives,
)
from run.memory.generated_skills import transfer_sources
from run.memory.sqlite_support import (
    content_hash as _hash,
    filename_key as _filename_key,
    row_meta as _row_meta,
)

class PromotionStoreMixin:
    if TYPE_CHECKING:
        _lock: threading.RLock
        _new_meta = SqliteMemoryStore._new_meta
        _row_by_filename = SqliteMemoryStore._row_by_filename
        root: Path
        user: str

    def _promote_row(
        self,
        database: sqlite3.Connection,
        row: sqlite3.Row,
        target_tier: str,
        current: datetime,
        *,
        merged_content: str | None = None,
        target_filename: str | None = None,
        memory_type: str | None = None,
        require_explicit_type: bool = False,
    ) -> None:
        source_tier = str(row["tier"])
        if str(row["domain"]) == "state":
            raise rules.MemoryError("state 记忆不参与晋升")
        if (source_tier == "permanent" or target_tier not in rules.TIERS or row["paused"]
                or rules.TIERS.index(target_tier) <= rules.TIERS.index(source_tier)):
            raise rules.MemoryError(f"无效记忆晋升：{source_tier}→{target_tier}")
        target_name = validation.normalize_memory_filename(target_filename or row["filename"])
        target = self._row_by_filename(database, target_name)
        content = str(row["content"])
        if merged_content is not None:
            content = validation._normalise_text(merged_content)
            if not content or validation.contains_sensitive_credential(content):
                raise rules.MemoryError("融合后的记忆内容无效或包含疑似敏感凭据")
        content, _ = validation.validate_memory_fragment_size(
            content,
            memory_type,
            operation="融合后的记忆" if merged_content is not None else "晋升记忆",
            require_explicit_type=require_explicit_type,
        )
        if target is not None and int(target["id"]) != int(row["id"]):
            raise rules.MemoryError("晋升只允许原行换层，跨层不得融合；请使用关联")
        if target_tier == "permanent":
            from run.memory.skill_work import enqueue_promoted
            if row["domain"] == "fact":
                enqueue_promoted(database, row, clock.iso(current))
            meta = {
                "tier_entered_at": clock.iso(current),
                "expires_at": None,
            }
        else:
            meta = self._new_meta(
                target_tier,
                current,
                source_meta=_row_meta(row),
                content_changed=merged_content is not None,
            )
        database.execute(
            """
            UPDATE memory_fragments SET filename=?, filename_key=?, tier=?,
                content=?, content_hash=?, weight=0, last_weight_date=NULL,
                tier_entered_at=?, expires_at=?, content_updated_at=?, evidence_at=?, evidence_order=?,
                revision=revision+1 WHERE id=?
            """,
            (
                target_name,
                _filename_key(target_name),
                target_tier,
                content,
                _hash(content),
                meta["tier_entered_at"],
                meta["expires_at"],
                clock.iso(current)
                if merged_content is not None
                else row["content_updated_at"],
                clock.iso(current) if merged_content is not None else row["evidence_at"],
                None if merged_content is not None else row["evidence_order"],
                int(row["id"]),
            ),
        )
        transfer_sources(database, int(row["id"]), row["content_hash"],
                         [(int(row["id"]), target_name, _hash(content))])

    def _promote_location(
        self,
        location: Any,
        target_tier: str,
        current: datetime,
        *,
        merged_content: str | None = None,
        target_filename: str | None = None,
        memory_type: str | None = None,
        require_explicit_type: bool = False,
    ) -> None:
        with self._lock, connection(self.root, self.user, write=True) as database:
            row = self._row_by_filename(database, location.filename, tier=location.tier)
            if row is None:
                raise rules.MemoryError(f"晋升来源不存在：{location.filename}")
            self._promote_row(
                database,
                row,
                target_tier,
                current,
                merged_content=merged_content,
                target_filename=target_filename,
                memory_type=memory_type,
                require_explicit_type=require_explicit_type,
            )

    def _split_promote_location(
        self,
        location: Any,
        target_tier: str,
        current: datetime,
        split_into: list[dict[str, Any]],
        *,
        memory_type: str | None = None,
        require_explicit_type: bool = False,
    ) -> list[str]:
        """Atomically split a fragment in its current tier.

        A split is a structural rewrite of the same memory rather than a new
        lifecycle.  Child rows therefore inherit the source expiry and tier
        entry timestamps and daily locks. Only the primary child keeps the score.
        Every child is validated before the source row is removed; any later
        SQLite or validation failure rolls the whole write transaction back.
        """
        if target_tier not in rules.TIERS:
            raise rules.MemoryError(f"未知记忆档位：{target_tier}")
        if not isinstance(split_into, list) or not split_into:
            raise rules.MemoryError("拆分晋升至少需要一个子碎片")

        with self._lock, connection(self.root, self.user, write=True) as database:
            row = self._row_by_filename(
                database, location.filename, tier=location.tier
            )
            if row is None:
                raise rules.MemoryError(f"晋升来源不存在：{location.filename}")
            targets = split_row(database, row, target_tier, current, split_into, memory_type=memory_type,
                                require_explicit_type=require_explicit_type)
            return [filename for _, filename, _ in targets]


def split_row(database, row, target_tier, current, split_into, *, memory_type=None,
              require_explicit_type=False, rebind_portrait=False):
    """The caller owns the write transaction and has already resolved the exact source revision."""
    if row["paused"] or database.execute(
            "SELECT 1 FROM memory_fact_replacements WHERE older_id=? OR newer_id=?",
            (row["id"], row["id"])).fetchone():
        raise rules.MemoryError("暂停或存在替代关系的记忆不能拆分")
    if str(row["tier"]) == "permanent" and not rebind_portrait:
        raise rules.MemoryError("永久记忆不能继续晋升")
    if str(row["domain"]) == "state":
        raise rules.MemoryError("state 记忆不参与晋升")

    source_id = int(row["id"])
    reserved_keys = {
        str(item["filename_key"])
        for item in database.execute(
            "SELECT filename_key FROM memory_fragments WHERE id!=?",
            (source_id,),
        ).fetchall()
    }
    prepared: list[tuple[str, str]] = []

    def unique_name(raw_name: Any) -> str:
        requested = validation.normalize_memory_filename(raw_name)
        stem = requested[:-3]
        candidate = requested
        index = 2
        while _filename_key(candidate) in reserved_keys:
            suffix = f"-{index}"
            candidate = validation.normalize_memory_filename(
                f"{stem[: max(1, rules.FILENAME_MAX_CHARS - len(suffix))]}{suffix}"
            )
            index += 1
        reserved_keys.add(_filename_key(candidate))
        return candidate

    for child in split_into:
        if not isinstance(child, dict):
            raise rules.MemoryError("拆分晋升的子碎片必须是对象")
        filename = unique_name(child.get("filename"))
        content = validation._normalise_text(child.get("content"))
        if not content:
            raise rules.MemoryError("拆分晋升的子碎片内容不能为空")
        if validation.contains_sensitive_credential(content):
            raise rules.MemoryError("拆分晋升的子碎片包含疑似敏感凭据")
        content, _ = validation.validate_memory_fragment_size(
            content,
            child.get("memory_type", memory_type),
            operation="拆分晋升的子碎片",
            require_explicit_type=require_explicit_type,
        )
        prepared.append((filename, content))

    # Delete only after every child has passed validation.  The
    # foreign-key cascade also removes the source's old weight events.
    if target_tier != row["tier"]:
        raise rules.MemoryError("拆分不能跨层或借机延寿")
    if database.execute("""SELECT 1 FROM memory_links l LEFT JOIN memory_auto_links a USING(origin,target,kind)
            WHERE (l.origin=? OR l.target=?) AND (NOT ? OR a.origin IS NULL OR l.kind NOT IN ('related','supplements'))
            UNION ALL SELECT 1 FROM memory_index WHERE fragment_id=? AND pinned""",
            (source_id, source_id, rebind_portrait, source_id)).fetchone():
        raise rules.MemoryError("原碎片有手动索引或关联，无法确定归属，请先人工核对后再拆分")
    days = database.execute("SELECT evidence_date,reason,source,created_at FROM memory_weight_events "
                            "WHERE fragment_id=?", (source_id,)).fetchall()
    archives = split_source_archives(database, source_id)
    had_sources = had_history_sources(database, source_id)
    from run.memory.scoring import structural_floor
    floor = structural_floor(database, row)
    if not rebind_portrait:
        mark_important_source(database, source_id, "promoted")
    database.execute("DELETE FROM memory_fragments WHERE id=?", (source_id,))
    targets = []
    for index, (filename, content) in enumerate(prepared):
        inserted = database.execute(
            """
            INSERT INTO memory_fragments(
                filename, filename_key, tier, content, content_hash,
                weight, created_at, content_updated_at, last_used_at,
                last_weight_date, tier_entered_at, expires_at, domain
            ) VALUES(?, ?, ?, ?, ?, 0, ?, ?, ?, NULL, ?, ?, ?)
            """,
            (
                filename,
                _filename_key(filename),
                target_tier,
                content,
                _hash(content),
                row["created_at"],
                clock.iso(current),
                row["last_used_at"],
                row["tier_entered_at"],
                row["expires_at"],
                row["domain"],
            ),
        )
        if inserted.lastrowid is None:
            raise RuntimeError("Memory promotion insert did not return an identifier")
        database.execute("UPDATE memory_fragments SET evidence_at=?,evidence_order=? WHERE id=?",
                         (*floor, inserted.lastrowid))
        inherit_source_archives(database, inserted.lastrowid, archives, had_sources=had_sources)
        if index == 0:
            database.execute("UPDATE memory_fragments SET weight=?,last_weight_date=? WHERE id=?",
                             (row["weight"], row["last_weight_date"], inserted.lastrowid))
        database.executemany("INSERT OR IGNORE INTO memory_weight_events "
                             "(fragment_id,evidence_date,reason,source,created_at) VALUES(?,?,?,?,?)",
                             [(inserted.lastrowid, d, r if index == 0 else "inherited", s, t)
                              for d, r, s, t in days])
        database.execute("INSERT OR IGNORE INTO memory_consumed SELECT event,?,evidence_day "
                         "FROM memory_consumed WHERE fragment_id=?", (inserted.lastrowid, source_id))
        targets.append((inserted.lastrowid, filename, _hash(content)))
    transfer_sources(database, source_id, row["content_hash"], targets)
    return targets
