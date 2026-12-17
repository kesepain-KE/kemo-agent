"""Internal mixin for the SQLite memory store."""

from __future__ import annotations

import threading

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from run.memory.sqlite import SqliteMemoryStore

from datetime import date, datetime, timedelta
import json
import math
from pathlib import Path
import sqlite3
from typing import Any

import run.memory.clock as clock
import run.memory.rules as rules
import run.memory.validation as validation
from run.memory.store import connection, database_path
from run.memory.sources import (
    had_history_sources, inherit_source_archives, merge_history_sources, split_source_archives,
)
from run.memory.generated_skills import transfer_sources
from run.memory.sqlite_support import (
    content_hash as _hash,
    entry_from_row as _entry_from_row,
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
        if source_tier == "permanent" or target_tier not in rules.TIERS:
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
            if str(target["domain"]) != str(row["domain"]):
                raise rules.MemoryError("不同记忆域不能融合")
            if merged_content is None or str(target["tier"]) != target_tier:
                raise rules.MemoryError(f"晋升目标已存在同名记忆：{target_name}")
            target_meta = self._new_meta(
                target_tier,
                current,
                source_meta=_row_meta(target),
                content_changed=True,
            )
            database.execute(
                """
                UPDATE memory_fragments SET content=?, content_hash=?,
                    weight=0, last_weight_date=NULL, tier_entered_at=?,
                    expires_at=?, content_updated_at=?, revision=revision+1
                WHERE id=?
                """,
                (
                    content,
                    _hash(content),
                    target_meta["tier_entered_at"],
                    target_meta["expires_at"],
                    clock.iso(current),
                    int(target["id"]),
                ),
            )
            database.execute(
                "DELETE FROM memory_weight_events WHERE fragment_id=?",
                (int(target["id"]),),
            )
            destination = [(int(target["id"]), target_name, _hash(content))]
            transfer_sources(database, int(target["id"]), target["content_hash"], destination)
            transfer_sources(database, int(row["id"]), row["content_hash"], destination)
            merge_history_sources(database, row["id"], target["id"])
            database.execute(
                "DELETE FROM memory_fragments WHERE id=?", (int(row["id"]),)
            )
            return
        if target_tier == "permanent":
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
                tier_entered_at=?, expires_at=?, content_updated_at=?,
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
                int(row["id"]),
            ),
        )
        database.execute(
            "DELETE FROM memory_weight_events WHERE fragment_id=?", (int(row["id"]),)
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
        """Atomically replace one promoted fragment with several child rows.

        A split is a structural rewrite of the same memory rather than a new
        lifecycle.  Child rows therefore inherit the source expiry and tier
        entry timestamps, start at weight zero, and receive no weight events.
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
            if str(row["tier"]) == "permanent":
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
            archives = split_source_archives(database, source_id)
            had_sources = had_history_sources(database, source_id)
            database.execute("DELETE FROM memory_fragments WHERE id=?", (source_id,))
            targets = []
            for filename, content in prepared:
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
                inherit_source_archives(database, inserted.lastrowid, archives, had_sources=had_sources)
                targets.append((inserted.lastrowid, filename, _hash(content)))
            transfer_sources(database, source_id, row["content_hash"], targets)
            return [filename for filename, _content in prepared]
