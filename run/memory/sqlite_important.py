"""Internal mixin for the SQLite memory store."""

from __future__ import annotations

import threading
import json
from run.memory import portrait
import uuid

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from run.memory.sqlite import SqliteMemoryStore

from datetime import datetime
from pathlib import Path
import re
import sqlite3
from typing import Any

import run.memory.clock as clock
import run.memory.rules as rules
import run.memory.validation as validation
from run.memory.store import connection

IMPORTANT_WARNING = (
    "部分记忆依据已过期或发生变化，请注意甄别。\n"
    "与当前事实或用户最新说明冲突时，以最新信息为准。\n\n"
)
_WARN_ONLY = {"source_changed", "source_expired", "source_archived", "source_promoted"}


def mark_important_source(db: sqlite3.Connection, fragment_id: int, reason: str) -> None:
    """Record only known lifecycle transitions, in the same transaction as the change."""
    if db.execute("SELECT 1 FROM memory_important_sources WHERE fragment_id=?", (fragment_id,)).fetchone():
        db.execute(
            """INSERT INTO memory_meta(key,value) VALUES(?, '1')
               ON CONFLICT(key) DO UPDATE SET value=value+1 WHERE value NOT GLOB '*[^0-9]*'""",
            ("important_view_" + reason,),
        )
        if reason == "corrected":
            db.execute("INSERT OR IGNORE INTO memory_meta VALUES(?, '1')",
                       (f"important_view_invalid_{fragment_id}",))


class ImportantStoreMixin:
    if TYPE_CHECKING:
        _lock: threading.RLock
        _row_by_filename = SqliteMemoryStore._row_by_filename
        config: dict[str, Any]
        root: Path
        user: str

    def _important_view_snapshot(
        self, *, now: datetime | None = None,
    ) -> tuple[dict[str, Any], list[sqlite3.Row]]:
        current = now or clock.current_time()
        with connection(self.root, self.user) as database:
            # Count and source rows must describe the same read-only snapshot.
            meta = dict(database.execute(
                "SELECT key, value FROM memory_meta WHERE key GLOB 'important_view_*'"
            ))
            rows = database.execute(
                """
                SELECT fragment.id, fragment.filename, fragment.tier, fragment.paused, fragment.domain,
                       fragment.content_hash, fragment.expires_at,
                       source.content_hash AS expected_hash
                FROM memory_important_sources AS source
                LEFT JOIN memory_fragments AS fragment ON fragment.id=source.fragment_id
                ORDER BY fragment.filename_key
                """
            ).fetchall()
            publication = database.execute("SELECT * FROM memory_portrait").fetchone()
            pending = database.execute("SELECT value FROM memory_meta WHERE key='portrait_export'").fetchone()
        if not meta and not rows:
            # Preserve legacy/manual files, but never claim verified provenance.
            return {
                "status": "untracked", "is_current": False,
                "reason_codes": ["sources_untracked"],
                "reason": "未记录来源，暂无法校验有效性。",
            }, rows
        reasons: dict[str, str] = {}
        invalid: set[int] = set()
        try:
            revision = meta.pop("important_view_revision", None)
            if revision is not None and not re.fullmatch("[0-9a-f]{32}", str(revision)):
                raise ValueError
            if any(not str(value).isdecimal() for value in meta.values()):
                raise ValueError
            archived = int(meta.get("important_view_archived", 0))
            promoted = int(meta.get("important_view_promoted", 0))
            withdrawn = int(meta.get("important_view_withdrawn", 0))
            expected_count = int(meta["important_view_count"]) - archived - promoted - withdrawn
            if withdrawn:
                reasons["source_withdrawn"] = "来源已由在线整理移出活跃记忆"
            if archived:
                reasons["source_archived"] = "来源记忆已到期归档"
            if promoted:
                reasons["source_promoted"] = "来源记忆已晋升"
            if int(meta.get("important_view_corrected", 0)):
                invalid.update(int(k.removeprefix("important_view_invalid_")) for k in meta
                               if re.fullmatch(r"important_view_invalid_[0-9]+", k))
                if not invalid and publication:
                    reasons["invalid_metadata"] = "缺少纠正来源"
                reasons["source_corrected"] = "来源事实已纠正"
            if expected_count < 0:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            expected_count = len(rows)
            reasons["invalid_metadata"] = "来源记录异常"
        if len(rows) > expected_count:
            reasons["invalid_metadata"] = "来源记录异常"
        if len(rows) < expected_count or any(row["id"] is None for row in rows):
            reasons["source_missing"] = "来源记忆已删除或清理"
        for row in rows:
            if row["id"] is None:
                continue
            if not all(re.fullmatch("[0-9a-f]{64}", str(row[key])) for key in ("content_hash", "expected_hash")):
                reasons["invalid_metadata"] = "来源记录异常"
            if row["paused"] or row["domain"] not in rules.memory_domains_for_profile(self.config):
                reasons["source_revoked"] = "来源已暂停或当前模式不允许"
            if str(row["tier"]) == "permanent" and not publication:
                reasons["source_promoted"] = "来源已转为长期记忆"
            elif row["tier"] not in portrait.permitted(self.config) or (
                    row["tier"] == "permanent" and row["domain"] != "relation"):
                reasons["source_revoked"] = "画像来源未获许可"
            elif row["expires_at"] is not None:
                expires_at = clock.parse_time(row["expires_at"])
                if expires_at is None:
                    reasons["invalid_metadata"] = "来源记录异常"
                elif expires_at <= current:
                    reasons["source_expired"] = "来源记忆已到期"
            if str(row["content_hash"]) != str(row["expected_hash"]):
                reasons["source_changed"] = "来源内容已更新"
            if not clock.is_active(row, current) or row["content_hash"] != row["expected_hash"]:
                invalid.add(row["id"])
        status: dict[str, Any] = {
            "status": "invalid" if reasons else "valid",
            "is_current": not reasons,
            "reason_codes": list(reasons),
            "reason": "；".join(reasons.values()) + "。" if reasons else "来源校验通过。",
        }
        if publication:
            status["_body"] = publication["body"]
            status["export_pending"] = bool(pending and pending[0] == publication["revision"])
            bindings = json.loads(publication["segments"])
            known = {r["id"] for r in rows}
            missing = {n for group in bindings for n in group["sources"]} - known
            portrait.page_validity(status, publication, invalid | missing)
        return status, rows

    def important_view_status(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Explain eligibility without exposing source content or changing weights."""
        status, _ = self._important_view_snapshot(now=now)
        status.pop("_body", None)
        return status

    def important_view(self, *, enabled: bool, budget: int) -> tuple[dict[str, Any], str, str]:
        """Read the original and the prompt candidate before truncation under the publisher's lock."""
        with self._lock:
            path = self.root / "users" / self.user / "memory_temporary_important.md"
            status, _ = self._important_view_snapshot()
            published = status.pop("_body", None)
            try:
                if path.is_symlink():
                    raise OSError
                content = published if status.get("export_pending") else path.read_text("utf-8-sig")
                if (published is not None and content.strip() != published.strip()
                        and not {"source_revoked", "source_missing"}.intersection(status["reason_codes"])):
                    status.update(status="invalid", is_current=False, reason_codes=["manual_revision"],
                                  reason="手动修改尚未重新核对来源。")
                if not content.strip():
                    status.update(status="empty", is_current=False, reason_codes=["empty_content"],
                                  reason="当前没有记忆内容。")
            except (OSError, UnicodeError) as exc:
                content = ""
                missing = isinstance(exc, FileNotFoundError)
                status.update(status="empty", is_current=False,
                              reason_codes=["missing_file" if missing else "unreadable_file"],
                              reason="临时重要记忆不存在。" if missing else "临时重要记忆不可读取。")
        warnable = _WARN_ONLY | ({"source_corrected", "source_withdrawn"} if status.get("segments") else set())
        warning = status["status"] == "invalid" and set(status["reason_codes"]) <= warnable
        prefix = IMPORTANT_WARNING if warning and not status.get("segments") else ""
        candidate = ""
        if not enabled:
            mode = "disabled"
        elif not (status["is_current"] or warning):
            mode = "blocked"
        elif budget <= len(prefix):
            mode = "budget"
        else:
            mode = "warning" if warning else "normal"
            candidate = prefix + content.strip()
        status.update(prompt_eligible=bool(candidate), injection_mode=mode, warning_only=warning)
        if status.get("segments") and candidate:
            # The changing part belongs in the dynamic tail; do not churn the prefix.
            limit, count = 0, 0
            for item in status["segments"]:
                length = item["length"] + (2 if count else 0)
                if limit + length > budget:
                    break
                limit += length
                count += 1
            candidate = content.strip()[:limit]
            status["invalid_memory"] = [tag for tag in status["invalid_memory"] if int(tag[1:]) <= count]
            status["prompt_eligible"] = bool(candidate)
            if not candidate:
                status["injection_mode"] = "budget"
        if not (status["is_current"] or warning) and status["reason_codes"] not in (["manual_revision"], ["sources_untracked"]):
            content = ""
        return status, content, candidate

    def load_important_view_sources(self) -> frozenset[str]:
        status, rows = self._important_view_snapshot()
        if status["status"] != "valid":
            return frozenset()
        return frozenset(str(row["filename"]) for row in rows)

    def important_view_is_current(self) -> bool:
        return bool(self.important_view_status()["is_current"])

    def set_important_view_sources(
        self,
        filenames: list[str],
        *,
        now: datetime | None = None,
        body: str | None = None, segments=None, manifest=None, proposals=(),
    ) -> list[str]:
        current = now or clock.current_time()
        normalized = list(
            dict.fromkeys(validation.normalize_memory_filename(name) for name in filenames)
        )
        with self._lock, connection(self.root, self.user, write=True) as database:
            frozen = []
            if manifest is not None:
                frozen = portrait.snapshot(database, self, current)
                if portrait.fingerprint(database, frozen) != manifest:
                    raise rules.MemoryError("巡检期间记忆发生变化，请重新更新")
                maintenance = portrait.maintain(database, proposals, frozen)
                ids = [e["id"] for e in maintenance if e["status"] == "needs_review"]
                database.execute("INSERT OR REPLACE INTO memory_meta VALUES('portrait_review_ids',?)", (json.dumps(ids),))
                database.execute("DELETE FROM memory_meta WHERE key='portrait_progress'")
            rows: list[sqlite3.Row] = []
            for filename in normalized:
                row = self._row_by_filename(database, filename)
                if row is not None and row["expires_at"] is not None:
                    expires = clock.parse_time(row["expires_at"])
                    if expires is None or expires <= current:
                        raise rules.MemoryError("热画像不能引用已到期的来源")
                if row is None or not portrait.eligible(self.config, row, current):
                    raise rules.MemoryError(
                        f"临时重要记忆来源不是有效临时碎片：{filename}"
                    )
                if manifest is not None and not any(r["id"] == row["id"] for r in frozen):
                    raise rules.MemoryError("画像来源未包含在授权清单")
                rows.append(row)
            revision = uuid.uuid4().hex
            database.execute("DELETE FROM memory_portrait")
            database.execute("DELETE FROM memory_meta WHERE key='portrait_export'")
            if body is not None:
                database.execute("INSERT INTO memory_meta VALUES('portrait_export',?)", (revision,))
                database.execute("INSERT INTO memory_portrait VALUES(1,?,?,?)",
                                 (revision, body, json.dumps(segments or [])))
            database.execute("DELETE FROM memory_meta WHERE key GLOB 'important_view_*'")
            database.execute(
                "INSERT INTO memory_meta(key,value) VALUES('important_view_revision',?)", (revision,)
            )
            database.execute("DELETE FROM memory_important_sources")
            database.executemany(
                """
                INSERT INTO memory_important_sources(
                    fragment_id, content_hash, updated_at
                ) VALUES(?, ?, ?)
                """,
                [
                    (int(row["id"]), str(row["content_hash"]), clock.iso(current))
                    for row in rows
                ],
            )
            database.execute(
                "INSERT OR REPLACE INTO memory_meta(key, value) VALUES('important_view_count', ?)",
                (str(len(rows)),),
            )
            if manifest is not None:
                state = portrait.fingerprint(database, portrait.snapshot(database, self, current))
                database.execute("INSERT OR REPLACE INTO memory_meta VALUES('portrait_watermark',?)", (state,))
        return normalized

    def integrity_issues(self) -> list[str]:
        issues: list[str] = []
        with connection(self.root, self.user) as database:
            meta = database.execute(
                "SELECT value FROM memory_meta WHERE key='schema_version'"
            ).fetchone()
            if meta is None:
                issues.append("missing_schema_version")
            elif str(meta["value"]) != str(rules.MEMORY_SCHEMA_VERSION):
                issues.append(f"unsupported_schema_version:{meta['value']}")
            rows = database.execute(
                """
                SELECT filename, tier FROM memory_fragments
                WHERE content='' OR (tier='permanent' AND expires_at IS NOT NULL)
                """
            ).fetchall()
        issues.extend(f"invalid_row:{row['tier']}/{row['filename']}" for row in rows)
        return issues
