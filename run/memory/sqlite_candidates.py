"""Internal mixin for the SQLite memory store."""

from __future__ import annotations

import threading
from contextlib import nullcontext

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
from run.memory.control import (
    admissible, authorizes, explicit_grant, forget_row, matches_snapshot, retired, retire_pending, temporary_only,
)
import run.memory.rules as rules
import run.memory.validation as validation
from run.memory.scoring import apply_observations, observations, valid_at, latest_evidence
from run.memory.sources import HistorySourceBatch, register_sources, registered_cards
from run.memory.sqlite_important import mark_important_source
from run.memory.store import connection, database_path, inspect_database
from run.memory.sqlite_support import (
    content_hash as _hash,
    entry_from_row as _entry_from_row,
    filename_key as _filename_key,
    row_meta as _row_meta,
)

class CandidateStoreMixin:
    if TYPE_CHECKING:
        _insert_fragment = SqliteMemoryStore._insert_fragment
        _refresh_state_expiry = SqliteMemoryStore._refresh_state_expiry
        _lock: threading.RLock
        _promote_location = SqliteMemoryStore._promote_location
        _promote_row = SqliteMemoryStore._promote_row
        _row_by_filename = SqliteMemoryStore._row_by_filename
        _touch_row = SqliteMemoryStore._touch_row
        config: dict[str, Any]
        database_path = SqliteMemoryStore.database_path
        load_all = SqliteMemoryStore.load_all
        root: Path
        rules: dict[str, Any]
        user: str

    def _load_operation(
        self, database: sqlite3.Connection, operation_id: str
    ) -> dict[str, Any] | None:
        row = database.execute(
            "SELECT result_json FROM memory_operations WHERE operation_id=?",
            (operation_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            parsed = json.loads(str(row["result_json"]))
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _write_operation_result(
        self,
        database: sqlite3.Connection,
        operation_id: str,
        result: dict[str, Any],
        current: datetime,
    ) -> None:
        database.execute(
            """
            INSERT OR REPLACE INTO memory_operations(
                operation_id, completed_at, result_json
            ) VALUES(?, ?, ?)
            """,
            (
                operation_id,
                clock.iso(current),
                json.dumps(result, ensure_ascii=False, separators=(",", ":")),
            ),
        )
        limit = int(rules.MEMORY_OPERATION_HISTORY_LIMIT)
        database.execute(
            """
            DELETE FROM memory_operations WHERE operation_id IN (
                SELECT operation_id FROM memory_operations
                ORDER BY completed_at DESC LIMIT -1 OFFSET ?
            )
            """,
            (limit,),
        )

    def upsert_candidates(
        self,
        candidates: list[dict[str, Any]],
        *,
        source: dict[str, Any] | None = None,
        operation_id: str | None = None,
        history_sources: HistorySourceBatch | None = None,
        transaction: sqlite3.Connection | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        source = source or {}
        current = now or clock.current_time()
        created: list[str] = []
        updated: list[str] = []
        skipped_permanent: list[str] = []
        forgotten: list[str] = []
        rejected = 0
        weighted: list[str] = []
        daily_locked: list[str] = []
        content_updated: list[str] = []
        weight_events: list[dict[str, Any]] = []
        weight_skipped: list[dict[str, Any]] = []
        rejection_reasons: list[dict[str, Any]] = []
        normalized_operation_id = str(operation_id or "").strip()
        if len(normalized_operation_id) > 256:
            raise rules.MemoryError("记忆批次 operation_id 不能超过 256 个字符")
        with self._lock, (nullcontext(transaction) if transaction is not None
                          else connection(self.root, self.user, write=True)) as database:
            if normalized_operation_id:
                previous = self._load_operation(database, normalized_operation_id)
                if previous is not None:
                    return {
                        **previous,
                        "operation_id": normalized_operation_id,
                        "replayed": True,
                    }
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    rejected += 1
                    continue
                try:
                    domain = rules.normalize_memory_domain(candidate.get("memory_domain"))
                except rules.MemoryError:
                    rejected += 1
                    rejection_reasons.append({"reason": "invalid_memory_domain"})
                    continue
                if domain not in rules.memory_domains_for_profile(self.config):
                    rejected += 1
                    rejection_reasons.append({"reason": "domain_not_enabled"})
                    continue
                action = str(candidate.get("action") or "upsert").strip().casefold()
                raw_filename = candidate.get("filename") or candidate.get("target")
                content = validation._normalise_text(candidate.get("content"))
                ref = candidate.get("memory_ref")
                if ref:
                    try:
                        ref_tier, ref_name = str(ref).split(":", 1)
                        referenced = self._row_by_filename(database, ref_name, tier=ref_tier)
                        if referenced is None or (raw_filename and validation.normalize_memory_filename(raw_filename) != ref_name):
                            raise ValueError("stale_memory_ref")
                        expected = candidate.get("expected_content_hash")
                        if action == "revise" and not expected:
                            raise ValueError("missing_content_hash")
                        if ("expected_id" in candidate or "expected_revision" in candidate) and not matches_snapshot(
                                referenced, candidate.get("expected_id"), candidate.get("expected_revision")):
                            raise ValueError("stale_memory_revision")
                        if expected and expected != referenced["content_hash"]:
                            raise ValueError("stale_memory_content")
                    except (ValueError, rules.MemoryError) as exc:
                        rejected += 1
                        rejection_reasons.append({"memory_ref": ref, "reason": str(exc)})
                        continue
                    raw_filename = ref_name
                    if action == "reinforce":
                        content = str(referenced["content"])
                elif action in {"reinforce", "revise"}:
                    rejected += 1
                    rejection_reasons.append({"reason": "missing_memory_ref"})
                    continue
                if history_sources is not None:
                    seqs = candidate.get("evidence_rounds")
                    if (not seqs or not isinstance(seqs, list)
                            or any(type(n) is not int or n not in history_sources.cards
                                   or history_sources.cards[n][2] != "user_text"
                                   or not history_sources.cards[n][4] or history_sources.cards[n][4] > clock.local_day(current)
                                   or (n in history_sources.statements and not admissible(history_sources.statements[n]))
                                   for n in seqs)):
                        rejected += 1
                        rejection_reasons.append({"reason": "unsupported_source"})
                        continue
                    if (domain != "state" and action != "forget"
                            and any(temporary_only(history_sources.statements.get(n, "")) for n in seqs)):
                        rejected += 1
                        rejection_reasons.append({"reason": "temporary_only"})
                        continue
                    if action != "forget" and (domain == "state" or candidate.get("explicit") is not True) and any(
                            n in history_sources.requires_target and (
                                action == "revise" or not authorizes(history_sources.statements.get(n), content)
                            ) for n in seqs):
                        rejected += 1
                        rejection_reasons.append({"reason": "unverified_guidance_target"})
                        continue
                if action == "forget":
                    raw_filename = raw_filename or content
                    if not explicit_grant(history_sources, candidate, raw_filename, forget=True):
                        rejected += 1
                        rejection_reasons.append({"reason": "forget_requires_owner_request"})
                        continue
                    try:
                        filename = validation.normalize_memory_filename(raw_filename)
                    except rules.MemoryError:
                        rejected += 1
                        continue
                    row = self._row_by_filename(database, filename)
                    if row is not None and str(row["domain"]) != domain:
                        rejected += 1
                        rejection_reasons.append({"filename": filename, "reason": "memory_domain_mismatch"})
                        continue
                    if row is not None:
                        forgotten.append(str(row["filename"]))
                        forget_row(database, row)
                    else:
                        retire_pending(database, filename)
                    continue
                if (
                    action not in {"upsert", "create", "reinforce", "revise"}
                    or not content
                    or validation.contains_sensitive_credential(content)
                ):
                    rejected += 1
                    continue
                try:
                    filename = validation.normalize_memory_filename(raw_filename or content)
                    if action != "reinforce":
                        content, _ = validation.validate_memory_fragment_size(
                            content, "B" if domain == "state" else candidate.get("memory_type"),
                            operation="候选记忆")
                except rules.MemoryError:
                    rejected += 1
                    continue
                row = self._row_by_filename(database, filename)
                explicit = False
                if history_sources is not None and candidate.get("explicit") is True and domain != "state":
                    # Never seed a future promotion from a rejected permanent request.
                    if row is not None and row["content"] != content:
                        explicit = (
                            action == "revise"
                            and matches_snapshot(row, candidate.get("expected_id"), candidate.get("expected_revision"))
                            and explicit_grant(history_sources, candidate, content, replace=filename,
                                               upgrade=row["tier"] != "permanent")
                        )
                        reason = "unverified_replacement"
                    else:
                        explicit = explicit_grant(history_sources, candidate, content)
                        reason = "unverified_long_term_intent"
                    if not explicit:
                        rejected += 1
                        rejection_reasons.append({"reason": reason})
                        continue
                if retired(database, filename, content, history_sources, candidate):
                    rejected += 1
                    rejection_reasons.append({"reason": "retired_evidence"})
                    continue
                if row is not None and str(row["domain"]) != domain:
                    rejected += 1
                    rejection_reasons.append({"filename": filename, "reason": "memory_domain_mismatch"})
                    continue
                events = observations(history_sources, candidate, current)
                stamp, order = latest_evidence(database, row, events, history_sources)
                if row is not None and content != row["content"] and action != "reinforce":
                    if action == "upsert" and row["tier"] != "permanent":
                        rejected += 1
                        rejection_reasons.append({"filename": filename, "reason": "revision_requires_reference"})
                        continue
                    if events and stamp is None:
                        rejected += 1
                        rejection_reasons.append({"filename": filename, "reason": "stale_evidence"})
                        continue
                if (row is not None and action == "revise" and events
                        and all(database.execute("SELECT 1 FROM memory_consumed WHERE event=? AND fragment_id=?",
                                                 (event, row["id"])).fetchone() for _, _, event in events)):
                    rejected += 1
                    rejection_reasons.append({"filename": filename, "reason": "replayed_revision"})
                    continue
                if row is not None and not clock.is_active(row, current) and not (
                        events and action == "reinforce" and any(valid_at(row, day) for day, _, _ in events)):

                    rejected += 1
                    rejection_reasons.append({"filename": filename, "reason": "expired_memory"})
                    continue
                if action == "create" and row is not None:
                    rejected += 1
                    rejection_reasons.append({"filename": filename, "reason": "create_conflict"})
                    continue
                cards = registered_cards(history_sources, candidate)
                if cards is None:
                    rejected += 1
                    rejection_reasons.append({"filename": filename, "reason": "stale_history_evidence"})
                    continue
                if row is None:
                    tier = "permanent" if explicit and domain != "state" else "seven_days"
                    inserted = self._insert_fragment(
                        database, tier, filename, content,
                        clock.midnight(events[0][0]) if events and events[0][0] < clock.local_day(current) and not explicit else current, domain=domain
                    )
                    if stamp:
                        database.execute("UPDATE memory_fragments SET evidence_at=?, evidence_order=? WHERE id=?", (stamp, order, inserted["id"]))
                    register_sources(database, inserted["id"], history_sources, cards)
                    created.append(str(inserted["filename"]))
                    added, locked, skipped = apply_observations(
                        self, database, inserted, events, current, created=True)
                    if added:
                        weighted.append(filename)
                    if locked:
                        daily_locked.append(filename)
                    weight_events.extend({"filename": filename, "evidence_date": d} for d in added)
                    weight_skipped.extend({"filename": filename, "reason": r} for r in sorted(set(skipped)))
                    continue
                tier = str(row["tier"])
                changed = action != "reinforce" and str(row["content"]) != content
                if tier == "permanent" and not explicit:
                    skipped_permanent.append(filename)
                    continue
                if stamp or changed:
                    database.execute("UPDATE memory_fragments SET evidence_at=?, evidence_order=? WHERE id=?",
                                     (stamp or clock.iso(current), order, row["id"]))
                register_sources(database, row["id"], history_sources, cards)
                if changed:
                    if action == "revise":
                        mark_important_source(database, row["id"], "corrected")
                    content_updated.append(filename)
                    database.execute(
                        """
                        UPDATE memory_fragments SET content=?, content_hash=?,
                            content_updated_at=?, revision=revision+1 WHERE id=?
                        """,
                        (content, _hash(content), stamp or clock.iso(current), int(row["id"])),
                    )
                if explicit and tier != "permanent" and domain != "state":
                    refreshed = database.execute(
                        "SELECT * FROM memory_fragments WHERE id=?", (int(row["id"]),)
                    ).fetchone()
                    self._promote_row(database, refreshed, "permanent", current)
                elif tier != "permanent":
                    refreshed = database.execute(
                        "SELECT * FROM memory_fragments WHERE id=?", (int(row["id"]),)
                    ).fetchone()
                    added, locked, skipped = apply_observations(
                        self, database, refreshed, events, current, changed=changed)
                    if added:
                        weighted.append(filename)
                    if locked:
                        daily_locked.append(filename)
                    weight_events.extend({"filename": filename, "evidence_date": d} for d in added)
                    weight_skipped.extend({"filename": filename, "reason": r} for r in sorted(set(skipped)))
                updated.append(filename)
            result = {
                "created": created,
                "updated": updated,
                "skipped_permanent": skipped_permanent,
                "forgotten": forgotten,
                "rejected": rejected,
                "weighted": sorted(set(weighted)),
                "daily_locked": sorted(set(daily_locked)),
                "content_updated": sorted(set(content_updated)),
                "weight_events": weight_events,
                "weight_skipped": weight_skipped,
                "rejection_reasons": rejection_reasons,
            }
            if normalized_operation_id:
                self._write_operation_result(
                    database, normalized_operation_id, result, current
                )
                return {
                    **result,
                    "operation_id": normalized_operation_id,
                    "replayed": False,
                }
            return result

    def forget(self, query: str) -> list[str]:
        try:
            filename = validation.normalize_memory_filename(query)
        except rules.MemoryError:
            return []
        with self._lock, connection(self.root, self.user, write=True) as database:
            row = self._row_by_filename(database, filename)
            if row is None:
                retire_pending(database, filename)
                return []
            forget_row(database, row)
            return [str(row["filename"])]

    def review_due(self, *, now: datetime | None = None, errors=None, cancel_event=None) -> dict[str, list[str]]:
        """Reconcile old rows and archive; no provider or extra semantic writer."""
        from run.memory.archive import archive_expired
        current = now or clock.current_time()
        upgraded: list[str] = []
        deleted: list[str] = []
        with self._lock, connection(self.root, self.user) as database:
            rows = database.execute(
                """SELECT * FROM memory_fragments WHERE paused=0 AND tier != 'permanent' AND expires_at <= ?
                   ORDER BY expires_at, filename_key""", (clock.iso(current),),
            ).fetchall()
            from run.memory.sources import awaiting_evidence
            pending = awaiting_evidence(database, self) if rows else set()
        for row in rows:
            if row["id"] in pending:
                continue
            if cancel_event is not None and cancel_event.is_set():
                break
            tier, filename = row["tier"], row["filename"]
            threshold = rules.memory_upgrade_threshold(self.config, tier, row["domain"])
            try:
                if threshold and row["weight"] >= threshold:
                    with self._lock, connection(self.root, self.user, write=True) as db:
                        fresh = db.execute("SELECT * FROM memory_fragments WHERE id=? AND revision=?",
                                           (row["id"], row["revision"])).fetchone()
                        if fresh is None or clock.is_active(fresh, current):
                            continue
                        self._promote_row(db, fresh, self.rules[tier].next, current)
                    upgraded.append(filename)
                elif archive_expired(self, tier, filename, current)["archived"]:
                    deleted.append(filename)
            except Exception as exc:
                if errors is None:
                    raise
                errors.append({"filename": filename, "stage": "review", "type": type(exc).__name__,
                               "message": str(exc)})
        return {"upgraded": upgraded, "deleted": deleted}

    def search(self, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        query_key = validation._key(query)
        query_tokens = validation._tokens(query)
        tier_rank = {"seven_days": 1, "one_month": 2, "half_year": 3, "permanent": 4}
        with connection(self.root, self.user) as database:
            rows = database.execute("SELECT * FROM memory_fragments").fetchall()
        scored: list[tuple[float, sqlite3.Row]] = []
        now = clock.current_time()
        for row in rows:
            if not clock.is_active(row, now):
                continue
            title = Path(str(row["filename"])).stem
            title_key = validation._key(title)
            title_tokens = validation._tokens(title)
            overlap = len(query_tokens & title_tokens)
            substring = (
                2
                if query_key and (query_key in title_key or title_key in query_key)
                else 0
            )
            if overlap == 0 and substring == 0:
                continue
            relevance = substring + overlap / max(
                1, math.sqrt(len(query_tokens) * len(title_tokens))
            )
            score = (
                relevance * 10
                + tier_rank[str(row["tier"])]
                + min(int(row["weight"]), 1000) / 1000
            )
            scored.append((score, row))
        scored.sort(key=lambda pair: (-pair[0], str(pair[1]["filename"]).casefold()))
        return [
            dict(_entry_from_row(row), _score=score)
            for score, row in scored[: max(0, limit)]
        ]

    def select_tier_for_prompt(
        self,
        tier: str,
        *,
        max_files: int | None,
        mode: str = "full",
    ) -> Any:
        if tier not in rules.TIERS:
            raise rules.MemoryError(f"未知记忆档位：{tier}")
        if mode != "full":
            raise rules.MemoryConfigError(f"{tier} 记忆注入模式暂不支持：{mode}")
        if max_files is not None and (
            isinstance(max_files, bool)
            or not isinstance(max_files, int)
            or max_files < 0
        ):
            raise rules.MemoryConfigError(f"{tier} 记忆文件上限必须是非负整数或 null")
        with connection(self.root, self.user) as database:
            rows = database.execute(
                """
                SELECT * FROM memory_fragments WHERE tier=?
                ORDER BY weight DESC, filename_key
                """,
                (tier,),
            ).fetchall()
            now = clock.current_time()
            rows = [row for row in rows if clock.is_active(row, now)]
            historical: dict[int, list[str]] = {}
            for row in database.execute(
                """SELECT r.older_id, r.older_text FROM memory_fact_replacements r
                   JOIN memory_fragments f ON f.id=r.older_id
                   WHERE f.tier=? AND instr(f.content,r.older_text)>0 ORDER BY r.id""", (tier,),
            ):
                historical.setdefault(row["older_id"], []).append(row["older_text"])
            successors = {
                row[0] for row in database.execute(
                    """SELECT r.newer_id FROM memory_fact_replacements r JOIN memory_fragments f ON f.id=r.newer_id
                       WHERE f.tier=? AND instr(f.content,r.newer_text)>0""", (tier,),
                )
            }
        if tier != "permanent" and rules.memory_profile(self.config) == "companion":
            priority = {"state": 0, "relation": 1, "fact": 2}
            rows.sort(key=lambda row: (
                priority[str(row["domain"])], -int(row["weight"]), str(row["filename_key"]),
            ))
        selected_rows = (
            rows
            if tier == "permanent" or max_files is None
            else rows[:max_files]
        )
        selected = [_entry_from_row(row) for row in selected_rows]

        def line(row: sqlite3.Row) -> str:
            weight = "" if tier == "permanent" else f" (weight={row['weight']})"
            old = historical.get(row["id"], [])
            note = (
                "（仅以下原文片段已被替代，作为历史：" + "、".join(f"「{item}」" for item in old) + "）"
                if old else ""
            )
            if row["id"] in successors:
                note += "（其中有替代事实；作为现状前，须查看动态上下文中该事实是否仍为 current）"
            return f"- [{row['filename']}]{weight}{note} {row['content']}"

        text = "\n".join(line(row) for row in selected_rows)
        return rules.TierPromptSelection(
            tier=tier,
            items=tuple(selected),
            text=text,
            selected_ids=tuple(str(item["filename"]) for item in selected),
            original_chars=sum(len(str(row["content"])) for row in rows),
            injected_chars=len(text),
            original_items=len(rows),
            injected_items=len(selected),
            truncated=len(selected) < len(rows),
            source_files=(self.database_path(),) if selected else (),
            integrity_warnings=(),
        )

    def mark_used(
        self, filenames: list[str], *, now: datetime | None = None
    ) -> list[str]:
        # A read is not evidence. Only the claim-backed writer may score.
        return []

    def list_items(self) -> list[dict[str, Any]]:
        return self.load_all()

    def weight_status(self, tier: str, filename: str, *, now: datetime | None = None) -> dict[str, Any]:
        """Today's evidence lock is not necessarily an actual +1 (creation is zero)."""
        day = clock.local_day(now or clock.current_time())
        with connection(self.root, self.user) as database:
            row = self._row_by_filename(database, filename, tier=tier)
            event = database.execute(
                "SELECT reason FROM memory_weight_events WHERE fragment_id=? AND evidence_date=?",
                (row["id"], day),
            ).fetchone() if row is not None else None
        return {"weighted_today": event is not None and event["reason"] == "history_evidence",
                "weight_locked_today": event is not None, "weight_day": day,
                "weight_timezone": "Asia/Shanghai"}

    def weight_activity(self, start: datetime, end: datetime) -> dict[str, dict[str, Any]]:
        """Actual increments applied in a processing interval, excluding creation."""
        with inspect_database(self.root, self.user) as database:
            if database is None:
                return {}
            return self._weight_activity(database, start, end)

    @staticmethod
    def _weight_activity(database: sqlite3.Connection, start: datetime, end: datetime) -> dict[str, dict[str, Any]]:
        rows = database.execute(
            """SELECT f.filename, MAX(e.created_at) AS applied_at, COUNT(*) AS increments
               FROM memory_weight_events e JOIN memory_fragments f ON f.id=e.fragment_id
               WHERE e.reason NOT IN ('creation','renewal','inherited') AND e.created_at >= ? AND e.created_at < ?
               GROUP BY f.id""", (clock.iso(start), clock.iso(end)),
        ).fetchall()
        return {row["filename"]: {"applied_at": row["applied_at"], "increments": row["increments"]}
            for row in rows}

    def maintenance_snapshot(self, start: datetime, end: datetime) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        from run.memory.store import inspect_database

        with inspect_database(self.root, self.user, strict_path=True) as database:
            if database is None:
                return [], {}
            rows = database.execute(
                "SELECT filename, tier, weight, content_updated_at AS updated_at FROM memory_fragments"
            )
            return [dict(row) for row in rows], self._weight_activity(database, start, end)
