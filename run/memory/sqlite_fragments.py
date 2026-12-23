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
from run.memory.control import matches_snapshot, retired
from run.memory.store import connection, database_path
from run.memory.sqlite_support import (
    content_hash as _hash,
    entry_from_row as _entry_from_row,
    filename_key as _filename_key,
    row_meta as _row_meta,
)

class FragmentStoreMixin:
    if TYPE_CHECKING:
        _promote_row = SqliteMemoryStore._promote_row
        _lock: threading.RLock
        config: dict[str, Any]
        root: Path
        rules: dict[str, Any]
        user: str

    def database_path(self) -> Path:
        return database_path(self.root, self.user)

    def _row_by_filename(
        self,
        database: sqlite3.Connection,
        filename: str,
        *,
        tier: str | None = None,
    ) -> sqlite3.Row | None:
        normalized = validation.normalize_memory_filename(filename)
        if tier is None:
            return database.execute(
                "SELECT * FROM memory_fragments WHERE filename_key=?",
                (_filename_key(normalized),),
            ).fetchone()
        if tier not in rules.TIERS:
            raise rules.MemoryError(f"未知记忆档位：{tier}")
        return database.execute(
            "SELECT * FROM memory_fragments WHERE filename_key=? AND tier=?",
            (_filename_key(normalized), tier),
        ).fetchone()

    def _new_meta(
        self,
        tier: str,
        current: datetime,
        *,
        source_meta: dict[str, Any] | None = None,
        content_changed: bool = False,
    ) -> dict[str, Any]:
        rule = self.rules[tier]
        if tier == "permanent":
            raise rules.MemoryError(f"永久层不应创建生命周期索引：{tier}")
        source = source_meta or {}
        created_at = clock.parse_time(source.get("created_at")) or current
        content_updated_at = (
            current
            if content_changed
            else clock.parse_time(
                source.get("content_updated_at") or source.get("updated_at")
            )
            or current
        )
        last_used_at = clock.parse_time(source.get("last_used_at"))
        return {
            "weight": 0,
            "created_at": clock.iso(created_at),
            "content_updated_at": clock.iso(content_updated_at),
            "updated_at": clock.iso(content_updated_at),
            "last_used_at": clock.iso(last_used_at) if last_used_at else None,
            "last_weight_date": None,
            "tier_entered_at": clock.iso(current),
            "expires_at": clock.deadline(clock.local_day(current), rule.days) if rule.days is not None else None,
        }

    def _insert_fragment(
        self,
        database: sqlite3.Connection,
        tier: str,
        filename: str,
        content: str,
        current: datetime,
        *,
        source_meta: dict[str, Any] | None = None,
        domain: str = "fact",
    ) -> sqlite3.Row:
        domain = rules.normalize_memory_domain(domain)
        if domain not in rules.memory_domains_for_profile(self.config):
            raise rules.MemoryError("domain_not_enabled")
        if domain == "state" and tier != "seven_days":
            raise rules.MemoryError("state 记忆只能写入 seven_days")
        normalized = validation.normalize_memory_filename(filename)
        body = validation._normalise_text(content)
        if not body:
            raise rules.MemoryError("记忆内容不能为空")
        if validation.contains_sensitive_credential(body):
            raise rules.MemoryError("记忆内容包含疑似敏感凭据")
        validation.validate_memory_fragment_size(body, None, operation="记忆")
        if tier not in rules.TIERS:
            raise rules.MemoryError(f"未知记忆档位：{tier}")
        if self._row_by_filename(database, normalized) is not None:
            raise validation.MemoryNameConflict(f"同名记忆已存在：{normalized}")
        if tier == "permanent":
            timestamp = clock.iso(current)
            meta = {
                "weight": 0,
                "created_at": timestamp,
                "content_updated_at": timestamp,
                "last_used_at": None,
                "last_weight_date": None,
                "tier_entered_at": timestamp,
                "expires_at": None,
            }
        else:
            meta = self._new_meta(tier, current, source_meta=source_meta)
        database.execute(
            """
            INSERT INTO memory_fragments(
                filename, filename_key, tier, content, content_hash, weight,
                created_at, content_updated_at, last_used_at, last_weight_date,
                tier_entered_at, expires_at, domain, evidence_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                normalized,
                _filename_key(normalized),
                tier,
                body,
                _hash(body),
                int(meta["weight"]),
                meta["created_at"],
                meta["content_updated_at"],
                meta["last_used_at"],
                meta["last_weight_date"],
                meta["tier_entered_at"],
                meta["expires_at"],
                domain,
                meta["content_updated_at"],
            ),
        )
        return self._row_by_filename(database, normalized, tier=tier)  # type: ignore[return-value]

    def create_fragment(
        self,
        tier: str,
        filename: str,
        content: str,
        *,
        now: datetime | None = None,
        domain: str = "fact",
    ) -> dict[str, Any]:
        current = now or clock.current_time()
        with self._lock, connection(self.root, self.user, write=True) as database:
            self._check_retirement(database, validation.normalize_memory_filename(filename), content)
            row = self._insert_fragment(database, tier, filename, content, current, domain=domain)
            return _entry_from_row(row)

    def _refresh_state_expiry(self, database, row, current: datetime) -> None:
        if str(row["domain"]) != "state" or str(row["tier"]) != "seven_days":
            return
        rule = rules.memory_domain_rules(self.config).get("state", {})
        if not rule.get("refresh_expiry_on_update", False):
            return
        meta = self._new_meta("seven_days", current, source_meta=_row_meta(row))
        database.execute(
            "UPDATE memory_fragments SET tier_entered_at=?, expires_at=?, revision=revision+1 WHERE id=?",
            (meta["tier_entered_at"], meta["expires_at"], int(row["id"])),
        )

    def locate(self, filename: str) -> Any | None:
        normalized = validation.normalize_memory_filename(filename)
        with connection(self.root, self.user) as database:
            row = self._row_by_filename(database, normalized)
        if row is None:
            return None
        return rules.MemoryLocation(str(row["tier"]), str(row["filename"]))

    def locate_in_tier(self, tier: str, filename: str) -> Any | None:
        normalized = validation.normalize_memory_filename(filename)
        with connection(self.root, self.user) as database:
            row = self._row_by_filename(database, normalized, tier=tier)
        if row is None:
            return None
        return rules.MemoryLocation(tier, str(row["filename"]))

    def get_entry(self, tier: str, filename: str, *, active_only: bool = False, snapshot: bool = False) -> dict[str, Any] | None:
        with connection(self.root, self.user) as database:
            row = self._row_by_filename(database, filename, tier=tier)
        if active_only and not clock.is_active(row, clock.current_time()):
            return None
        return _entry_from_row(row, snapshot=snapshot) if row is not None else None

    def _entry(
        self, location: Any, meta: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        del meta
        entry = self.get_entry(location.tier, location.filename)
        if entry is None:
            issue = f"missing_row:{location.tier}/{location.filename}"
            raise rules.MemoryIntegrityError(
                issue, f"记忆表中不存在：{location.filename}"
            )
        return entry

    def load_tier(
        self, tier: str, *, now: datetime | None = None, include_expired: bool = False,
        snapshot: bool = False,
    ) -> list[dict[str, Any]]:
        now = now or clock.current_time()
        if tier not in rules.TIERS:
            raise rules.MemoryError(f"未知记忆档位：{tier}")
        with connection(self.root, self.user) as database:
            rows = database.execute(
                "SELECT * FROM memory_fragments WHERE tier=? ORDER BY filename_key",
                (tier,),
            ).fetchall()
        return [_entry_from_row(row, snapshot=snapshot) for row in rows
                if include_expired or clock.is_active(row, now)]

    def load_all(self, *, now: datetime | None = None, include_expired: bool = False) -> list[dict[str, Any]]:
        now = now or clock.current_time()
        with connection(self.root, self.user) as database:
            rows = database.execute(
                """
                SELECT * FROM memory_fragments
                ORDER BY CASE tier
                    WHEN 'permanent' THEN 4 WHEN 'half_year' THEN 3
                    WHEN 'one_month' THEN 2 ELSE 1 END DESC,
                    weight DESC, filename_key
                """
            ).fetchall()
        return [_entry_from_row(row) for row in rows if include_expired or clock.is_active(row, now)]

    def list_file_references(self) -> list[dict[str, Any]]:
        with connection(self.root, self.user) as database:
            rows = database.execute(
                """
                SELECT filename, tier, weight, content_updated_at
                FROM memory_fragments
                ORDER BY content_updated_at DESC, filename_key
                """
            ).fetchall()
        return [
            {
                "filename": str(row["filename"]),
                "tier": str(row["tier"]),
                "weight": int(row["weight"]),
                "updated_at": str(row["content_updated_at"]),
            }
            for row in rows
        ]

    def _touch_row(
        self,
        database: sqlite3.Connection,
        row: sqlite3.Row,
        current: datetime,
        *,
        content_changed: bool = False,
        reason: str = "reference",
        evidence_date: str | None = None,
        evidence_source: str = "manual",
    ) -> bool:
        if str(row["tier"]) == "permanent" or reason != "history_evidence":
            return False
        day = evidence_date or clock.local_day(current)
        inserted = (
            database.execute(
                """
            INSERT OR IGNORE INTO memory_weight_events(
                fragment_id, evidence_date, reason, source, created_at
            ) VALUES(?, ?, ?, ?, ?)
            """,
                (int(row["id"]), day, reason, evidence_source, clock.iso(current)),
            ).rowcount
            > 0
        )
        assignments = ["last_used_at=?", "revision=revision+1"]
        params: list[Any] = [clock.iso(current)]
        if inserted:
            assignments.extend(("weight=weight+1", "last_weight_date=MAX(COALESCE(last_weight_date, ''), ?)"))
            params.append(day)
        if content_changed:
            assignments.append("content_updated_at=?")
            params.append(clock.iso(current))
        params.append(int(row["id"]))
        database.execute(
            f"UPDATE memory_fragments SET {', '.join(assignments)} WHERE id=?",
            params,
        )
        return inserted

    def _touch_temporary(
        self,
        location: Any,
        current: datetime,
        *,
        content_changed: bool = False,
    ) -> bool:
        with self._lock, connection(self.root, self.user, write=True) as database:
            row = self._row_by_filename(database, location.filename, tier=location.tier)
            if row is None:
                raise rules.MemoryError(f"临时记忆不存在：{location.filename}")
            return self._touch_row(
                database,
                row,
                current,
                content_changed=content_changed,
                reason="content_update" if content_changed else "reference",
            )

    def _delete_location(self, location: Any) -> None:
        self.delete_fragment(location.tier, location.filename)

    def delete_fragment(self, tier: str, filename: str) -> bool:
        return self.retire_fragment(tier, filename) == "forgotten"

    def retire_fragment(self, tier: str, filename: str, *, expected: tuple[str, int] | None = None,
                        require_snapshot: bool = False) -> str:
        from run.memory.control import forget_row, retire_pending
        with self._lock, connection(self.root, self.user, write=True) as database:
            row = self._row_by_filename(database, filename, tier=tier)
            if require_snapshot and row is not None and expected is None:
                raise validation.MemoryInputError("遗忘现有碎片需要读取版本或成对的 id、revision")
            if expected is not None and (row is None or not matches_snapshot(row, *expected)):
                raise PermissionError("记忆已变化，请重新读取后确认目标")
            if row is None:
                if self._row_by_filename(database, filename) is not None:
                    return "tier_mismatch"
                retire_pending(database, validation.normalize_memory_filename(filename))
                return "retired"
            forget_row(database, row)
            return "forgotten"

    def _edit(self, db, row, body, name, current):
        if not clock.is_active(row, current):
            raise validation.FragmentValidationError("记忆已到期，不能通过编辑重新启用")
        body, _ = validation.validate_memory_fragment_size(body, None, operation="记忆")
        if validation.contains_sensitive_credential(body) or validation.contains_sensitive_credential(name):
            raise rules.MemoryError("记忆内容或标题包含疑似敏感凭据")
        conflict = self._row_by_filename(db, name)
        if conflict is not None and conflict["id"] != row["id"]:
            raise validation.MemoryNameConflict(f"目标记忆已存在：{name}")
        if body == row["content"] and name == row["filename"]:
            return row
        if name != row["filename"]:
            from run.memory.sqlite_important import mark_important_source
            from run.memory.generated_skills import transfer_sources
            mark_important_source(db, row["id"], "corrected")
            # A new name can follow the same fact, but new text must invalidate dependent skills.
            if body == row["content"]:
                transfer_sources(db, row["id"], row["content_hash"], [(row["id"], name, row["content_hash"])])
        db.execute(
            """UPDATE memory_fragments SET filename=?, filename_key=?, content=?,
               content_hash=?, content_updated_at=?, evidence_at=?, evidence_order=NULL, revision=revision+1 WHERE id=?""",
            (name, _filename_key(name), body, _hash(body), clock.iso(current), clock.iso(current), row["id"]),
        )
        return db.execute("SELECT * FROM memory_fragments WHERE id=?", (row["id"],)).fetchone()

    @staticmethod
    def _check_retirement(db, name, content):
        # Interactive saves use put_fragment; tools cannot revive a revoked value by renaming it.
        if retired(db, name, validation._normalise_text(content)):
            raise PermissionError("记忆已暂停或遗忘，请由本人在记忆页确认恢复")

    def edit_fragment(self, tier: str, filename: str, content: str, *,
                      new_filename: str | None = None, now: datetime | None = None,
                      expected: tuple[str, int] | None = None) -> str:
        name = validation.normalize_memory_filename(new_filename or filename)
        with self._lock, connection(self.root, self.user, write=True) as db:
            row = self._row_by_filename(db, filename, tier=tier)
            if row is None:
                raise validation.MemoryNotFound(f"记忆不存在：{tier}/{filename}")
            if expected is not None and not matches_snapshot(row, *expected):
                raise PermissionError("记忆已变化，请重新读取后确认目标")
            self._check_retirement(db, name, content)
            self._edit(db, row, content, name, now or clock.current_time())
        return name

    def put_fragment(self, filename: str, content: str, *, tier: str | None = None) -> dict[str, Any]:
        """An interactive save, including an optional tier change, is one write."""
        name = validation.normalize_memory_filename(filename)
        with self._lock, connection(self.root, self.user, write=True) as db:
            current = clock.current_time()
            row = self._row_by_filename(db, name)
            if row is None:
                return _entry_from_row(self._insert_fragment(db, tier or "seven_days", name, content, current))
            if tier and tier not in rules.TIERS:
                raise rules.MemoryError("未知记忆档位")
            row = self._edit(db, row, content, name, current)
            if tier and tier != row["tier"]:
                if row["tier"] == "permanent":
                    raise rules.MemoryError("永久记忆不能降级到临时层")
                if rules.TIERS.index(tier) < rules.TIERS.index(row["tier"]):
                    raise rules.MemoryError("临时记忆只能向更长期层级晋升")
                self._promote_row(db, row, tier, current)
                row = db.execute("SELECT * FROM memory_fragments WHERE id=?", (row["id"],)).fetchone()
            return _entry_from_row(row)
