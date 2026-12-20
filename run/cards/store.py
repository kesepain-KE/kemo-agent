"""Append-only RAW and atomic mutable VIEW, without legacy-window dependencies."""
from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from run.cards.errors import CardConflictError, CardSessionClosedError
from run.cards.meter import CardMeter, request_calibration_key
from run.cards.models import (
    RAW_KINDS, Card, CardSnapshot, CompactionBatch, json_text, session_key,
    utc_now, validate_summary,
)
from run.cards.schema import connection, read_connection, wal_session
from run.tools import tool_result_card_view


def _stored_view(raw: str, view: str | None, *, same_kind: bool = True):
    if same_kind and view == raw:
        return "null", 1
    return view, 0


class CardStore:
    def __init__(
        self, root: Path, user: str, *, meter: CardMeter | None = None,
        store_path: Path | None = None,
    ):
        self.root = Path(root).resolve()
        self.user = user
        self.meter = meter or CardMeter()
        self._store_path = store_path

    @property
    def path(self) -> Path:
        if self._store_path is not None:
            return self._store_path
        return self.root / "users" / self.user / "history" / "cards.sqlite3"

    def db(self, *, write=False):
        return connection(self.root, self.user, write=write, store_path=self._store_path)

    def wal_session(self):
        return wal_session(self.root, self.user, self._store_path)

    def inspect(self):
        return read_connection(self.root, self.user, store_path=self._store_path)

    def ensure_session(self, source: str, session_id: str) -> dict[str, Any]:
        key, now = session_key(source, session_id), utc_now()
        with self.db(write=True) as db:
            db.execute(
                "INSERT OR IGNORE INTO card_sessions "
                "(session_key,source,session_id,generation,meter_key,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (key, source, session_id, uuid4().hex, self.meter.key, now, now),
            )
            row = db.execute("SELECT * FROM card_sessions WHERE session_key=?", (key,)).fetchone()
            self._require_open(row)
            return dict(row)

    @staticmethod
    def _require_open(row) -> None:
        if row is None:
            raise CardConflictError("CardStream session does not exist")
        if row["lifecycle"] != "open":
            raise CardSessionClosedError(
                "CardStream 对话已经删除，不能复用原身份" if row["lifecycle"] == "deleted"
                else "CardStream 对话已经结束，请显式重新打开或新建会话")

    def session(self, source: str, session_id: str) -> dict[str, Any] | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM card_sessions WHERE session_key=?",
                             (session_key(source, session_id),)).fetchone()
            return dict(row) if row else None

    def append(
        self, source: str, session_id: str, integration_id: str, kind: str,
        payload: dict[str, Any], *, level: str | None = None,
        tool_call_id: str | None = None, event_key: str | None = None,
        expected_generation: str | None = None,
        transaction=None,
    ) -> Card:
        if kind not in RAW_KINDS or not isinstance(payload, dict) or not integration_id:
            raise ValueError("Invalid CardStream original event")
        if kind.startswith("tool_") and not tool_call_id:
            raise ValueError("Tool cards require a stable tool_call_id")
        if level is not None and level not in (
            {"initial", "guidance"} if kind == "user_text" else {"interim", "final"}
            if kind == "agent_text" else set()
        ):
            raise ValueError("Invalid historical card level")
        raw = json_text(payload)
        raw_tokens = self.meter.tokens(kind, payload)
        key = session_key(source, session_id)
        # Runtime registration/result routing and its historical event must
        # share one commit. Only trusted framework callers supply a connection.
        with (nullcontext(transaction) if transaction is not None else self.db(write=True)) as db:
            state = db.execute("SELECT * FROM card_sessions WHERE session_key=?", (key,)).fetchone()
            self._require_open(state)
            if expected_generation is not None and state["generation"] != expected_generation:
                raise CardConflictError("Stale session generation")
            if state["meter_key"] != self.meter.key:
                raise CardConflictError("Model meter changed; re-meter the active view before appending")
            if event_key is not None:
                old = db.execute("SELECT * FROM context_cards WHERE session_key=? AND event_key=?",
                                 (key, event_key)).fetchone()
                if old:
                    card = Card.from_row(old)
                    if (card.raw_payload_json, card.raw_kind, card.raw_level,
                        card.integration_id, card.tool_call_id) != (
                        raw, kind, level, integration_id, tool_call_id
                    ):
                        raise CardConflictError("An event key cannot identify different execution facts")
                    return card
            card_id, now, seq = "card_" + uuid4().hex, utc_now(), state["last_seq"] + 1
            view = tool_result_card_view(
                payload, {"root": str(self.root), "user": self.user, "session_id": session_id},
                raw_card_id=card_id,
            ) if kind == "tool_result" else payload
            view_json = json_text(view) if view is not payload else raw
            view_tokens = self.meter.tokens(kind, view) if view is not payload else raw_tokens
            db.execute(
                "INSERT INTO context_cards(card_id,session_key,integration_id,seq,"
                "raw_kind,raw_level,raw_payload,raw_tokens,view_kind,view_payload,view_uses_raw,view_tokens,"
                "token_active,view_revision,tool_call_id,event_key,meter_key,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,1,?,?,?,?)",
                (card_id, key, integration_id, seq, kind, level, raw, raw_tokens, kind,
                 *_stored_view(raw, view_json), view_tokens, tool_call_id, event_key, self.meter.key, now),
            )
            db.execute("UPDATE card_sessions SET last_seq=?,active_tokens=active_tokens+?,"
                       "updated_at=? WHERE session_key=?", (seq, view_tokens, now, key))
            record = json.loads(state["record_json"])
            if record.get("memory_status") == "completed":
                record["memory_status"] = "pending"
                record.pop("memory_target_seq", None)
                db.execute("UPDATE card_sessions SET record_json=? WHERE session_key=?",
                           (json_text(record), key))
            return Card.from_row(db.execute("SELECT * FROM context_cards WHERE card_id=?",
                                           (card_id,)).fetchone())

    def context_metrics(self, source: str, session_id: str, *, summary_details=False) -> dict[str, Any]:
        """Receipts and live status need the ledger check, not the RAW/VIEW bodies."""
        key = session_key(source, session_id)
        with self.db() as db:
            state = db.execute("SELECT last_seq,active_tokens,view_epoch FROM card_sessions "
                               "WHERE session_key=?", (key,)).fetchone()
            if state is None:
                raise CardConflictError("CardStream session does not exist")
            count, tokens = db.execute(
                "SELECT count(*),coalesce(sum(view_tokens),0) "
                "FROM context_cards WHERE session_key=? AND token_active=1", (key,),
            ).fetchone()
            if tokens != state["active_tokens"]:
                raise CardConflictError("Stored effective token count is inconsistent")
            summary = db.execute("SELECT card_id,compression_stage FROM context_cards WHERE session_key=? "
                                 "AND token_active=1 AND view_kind='summary'", (key,)).fetchone()
            info: dict[str, Any] = {"exists": summary is not None}
            if summary_details:
                info.update(card_id=summary[0] if summary else None, compression_stage=summary[1] if summary else 0)
            return {"last_seq": state["last_seq"], "history_tokens": tokens, "cards_active": count,
                    "view_epoch": state["view_epoch"], "summary": info}

    def snapshot(self, source: str, session_id: str) -> CardSnapshot:
        key = session_key(source, session_id)
        with self.db() as db:
            state = db.execute("SELECT * FROM card_sessions WHERE session_key=?", (key,)).fetchone()
            if state is None:
                raise CardConflictError("CardStream session does not exist")
            rows = db.execute("SELECT * FROM context_cards WHERE session_key=? "
                              "AND token_active=1 ORDER BY seq", (key,))
            cards = tuple(Card.from_row(row) for row in rows)
            if sum(c.view_tokens for c in cards) != state["active_tokens"]:
                raise CardConflictError("Stored effective token count is inconsistent")
            return CardSnapshot(key, state["generation"], state["last_seq"], state["view_epoch"],
                                state["active_tokens"], cards, state["meter_key"])

    def raw_page(
        self, source: str, session_id: str, *, after_seq: int = 0,
        through_seq: int | None = None, limit: int = 100, query: str = "",
    ) -> tuple[Card, ...]:
        if type(limit) is not int or not 1 <= limit <= 500 or type(after_seq) is not int or after_seq < 0:
            raise ValueError("Historical RAW reads require bounded pagination")
        where, values = ["session_key=?", "seq>?"], [session_key(source, session_id), after_seq]
        if through_seq is not None:
            where.append("seq<=?")
            values.append(through_seq)
        if query:
            where.append("instr(raw_payload,?)>0")
            values.append(query)
        with self.db() as db:
            rows = db.execute("SELECT * FROM context_cards WHERE " + " AND ".join(where)
                              + " ORDER BY seq LIMIT ?", (*values, limit)).fetchall()
            return tuple(Card.from_row(row) for row in rows)

    def first_user(self, snapshot: CardSnapshot) -> Card | None:
        """A tight summary budget can temporarily absorb even the first user card."""
        with self.db() as db:
            return self._first_user(db, snapshot)

    @staticmethod
    def _first_user(db, snapshot: CardSnapshot) -> Card | None:
        row = db.execute(
            "SELECT * FROM context_cards WHERE session_key=? AND seq<=? AND raw_kind='user_text' "
            "AND (token_active=1 OR absorbed_by IS NOT NULL) ORDER BY seq LIMIT 1",
            (snapshot.session_key, snapshot.last_seq),
        ).fetchone()
        return Card.from_row(row) if row else None

    def replace_prefix(
        self, batch: CompactionBatch, summary: dict[str, Any], *,
        before_commit: Callable[[], None] | None = None,
        validate_snapshot: Callable[[CardSnapshot], None] | None = None,
        retire_native: str = "",
    ) -> CardSnapshot:
        """CAS only the selected prefix; newly appended suffix events remain valid."""
        validate_summary(summary)
        if not batch.cards or batch.cards != batch.snapshot.cards[:len(batch.cards)]:
            raise ValueError("Compaction must consume a contiguous active prefix")
        if batch.snapshot.meter_key != self.meter.key:
            raise CardConflictError("Cannot compact a snapshot measured for another model")
        summary = batch.summary_payload(summary)
        summary["meta"]["created_at"] = utc_now()
        summary_tokens = self.meter.tokens("summary", summary)
        if summary_tokens > batch.summary_limit or summary_tokens >= batch.batch_tokens:
            raise ValueError(
                "Candidate summary exceeds capacity or does not reduce history: "
                f"summary={summary_tokens} limit={batch.summary_limit} batch={batch.batch_tokens}")
        key, host = batch.snapshot.session_key, batch.summary_card(summary, summary_tokens)
        retained = {card.card_id: card for card in batch.retained}
        if len(retained) != len(batch.retained) or host.card_id in retained or any(
            card.session_key != key or card.seq >= host.seq or card.raw_kind != "user_text"
            or card.view_kind != "user_text" or not card.token_active or card.absorbed_by is not None
            for card in batch.retained
        ):
            raise ValueError("Retained user cards must precede the checkpoint in the same session")
        with self.db(write=True) as db:
            state = db.execute("SELECT * FROM card_sessions WHERE session_key=?", (key,)).fetchone()
            self._require_open(state)
            if (state["generation"], state["view_epoch"], state["meter_key"]) != (
                batch.snapshot.generation, batch.snapshot.view_epoch, self.meter.key
            ):
                raise CardConflictError("The view changed while the summary was generated")
            rows = db.execute("SELECT * FROM context_cards WHERE session_key=? "
                              "AND token_active=1 AND seq<=? ORDER BY seq",
                              (key, batch.cards[-1].seq)).fetchall()
            actual = tuple(Card.from_row(row) for row in rows)
            if actual != batch.cards:
                raise CardConflictError("The selected prefix changed while generating its summary")
            previous = {card.card_id: card for card in actual}
            # Only an absorbed first user can be restored from outside the active prefix.
            # Read it before changing absorption links; withdrawn cards have no host.
            if retained.keys() - previous.keys():
                anchor = self._first_user(db, batch.snapshot)
                if anchor is None or anchor.token_active or not anchor.absorbed_by:
                    raise CardConflictError("The original user anchor is no longer recoverable")
                previous[anchor.card_id] = anchor
            for card in batch.cards:
                if card.card_id == host.card_id or card.card_id in retained:
                    continue
                db.execute("UPDATE context_cards SET token_active=0,absorbed_by=?,"
                           "view_revision=view_revision+1 WHERE card_id=?",
                           (host.card_id, card.card_id))
            for card in batch.retained:
                prior = previous.get(card.card_id)
                if prior == card:
                    continue
                if (prior is None or prior.seq != card.seq or prior.raw_kind != "user_text"
                        or prior.integration_id != card.integration_id or prior.raw_payload_json != card.raw_payload_json
                        or prior.view_revision + 1 != card.view_revision):
                    raise CardConflictError("The retained user identity or revision changed")
                updated = db.execute(
                    "UPDATE context_cards SET view_kind='user_text',view_payload=?,view_uses_raw=?,view_tokens=?,"
                    "token_active=1,view_revision=?,absorbed_by=NULL,meter_key=? "
                    "WHERE card_id=? AND session_key=? AND view_revision=?",
                    (*_stored_view(prior.raw_payload_json, card.view_payload_json),
                     card.view_tokens, card.view_revision, self.meter.key,
                     card.card_id, key, card.view_revision - 1),
                )
                if updated.rowcount != 1:
                    raise CardConflictError("The retained user view changed while generating the summary")
            db.execute("UPDATE context_cards SET view_kind='summary',view_payload=?,view_uses_raw=0,view_tokens=?,"
                       "token_active=1,view_revision=view_revision+1,"
                       "compression_stage=?,absorbed_by=NULL WHERE card_id=?",
                       (host.view_payload_json, summary_tokens, host.compression_stage, host.card_id))
            db.execute("UPDATE card_sessions SET active_tokens=active_tokens-?+?,"
                       "view_epoch=view_epoch+1,updated_at=? WHERE session_key=?",
                       (batch.batch_tokens, summary_tokens, utc_now(), key))
            cards = tuple(Card.from_row(row) for row in db.execute(
                "SELECT * FROM context_cards WHERE session_key=? AND token_active=1 ORDER BY seq",
                (key,)).fetchall())
            after = CardSnapshot(
                key, state["generation"], state["last_seq"], state["view_epoch"] + 1,
                state["active_tokens"] - batch.batch_tokens + summary_tokens, cards, self.meter.key,
            )
            if sum(card.view_tokens for card in cards) != after.history_tokens:
                raise CardConflictError("Stored effective token count is inconsistent after compaction")
            if validate_snapshot is not None:
                validate_snapshot(after)
            if retire_native:
                from run.cards.native_replay import retire_native_checkpoint
                if batch.host.seq != state["last_seq"]:
                    raise CardConflictError("切换摘要模式期间历史已更新")
                retire_native_checkpoint(db, key, state["generation"], retire_native, host.card_id)
            if before_commit is not None:
                before_commit()  # Also lets tests prove multi-row rollback.
        return after

    def remeter(self, source: str, session_id: str) -> CardSnapshot:
        """Refresh VIEW policy/tokens; immutable RAW and RAW tokens remain evidence."""
        key, total = session_key(source, session_id), 0
        with self.db(write=True) as db:
            state = db.execute("SELECT * FROM card_sessions WHERE session_key=?", (key,)).fetchone()
            self._require_open(state)
            if state["meter_key"] != self.meter.key:
                for row in db.execute("SELECT * FROM context_cards WHERE session_key=? AND token_active=1",
                                      (key,)).fetchall():
                    card = Card.from_row(row)
                    assert card.view_kind is not None and card.view_payload is not None
                    view = card.view_payload
                    if card.view_kind == "tool_result":
                        view = tool_result_card_view(
                            view, {"root": str(self.root), "user": self.user, "session_id": session_id},
                            raw_card_id=card.card_id,
                        )
                    tokens = self.meter.tokens(card.view_kind, view)
                    total += tokens
                    db.execute("UPDATE context_cards SET view_payload=?,view_uses_raw=?,view_tokens=?,meter_key=?,"
                               "view_revision=view_revision+1 WHERE card_id=?",
                               (*_stored_view(card.raw_payload_json, json_text(view),
                                              same_kind=card.raw_kind == card.view_kind),
                                tokens, self.meter.key, card.card_id))
                db.execute("UPDATE card_sessions SET active_tokens=?,meter_key=?,view_epoch=view_epoch+1 "
                           "WHERE session_key=?", (total, self.meter.key, key))
        return self.snapshot(source, session_id)

    def close(self, source: str, session_id: str, *, deleted: bool = False) -> None:
        with self.db(write=True) as db:
            self.require_idle(db, session_key(source, session_id), allow_detached_tools=not deleted)
            db.execute("UPDATE card_sessions SET lifecycle=?,updated_at=? WHERE session_key=? "
                       "AND lifecycle!='deleted'",
                       ("deleted" if deleted else "closed", utc_now(), session_key(source, session_id)))

    @staticmethod
    def require_idle(db, key: str, *, allow_detached_tools: bool = False) -> None:
        # Non-destructive lifecycle changes may retain recovered unknown tools in RAW.
        active = db.execute(
            "SELECT 1 FROM card_integrations i WHERE i.session_key=? AND "
            "(i.response_closed=0 OR EXISTS(SELECT 1 FROM card_tool_executions t "
            "WHERE t.integration_id=i.integration_id AND t.execution_live=1 AND NOT "
            "(? AND t.status='interrupted_unknown' AND "
            "coalesce(json_extract(i.record_json,'$.recovery.tools_detached'),0)=1)))",
            (key, allow_detached_tools),
        ).fetchone()
        if active:
            raise CardConflictError("会话仍有活动整合或未确认退出的工具，不能关闭、删除或重置")

    def save_auto_context(self, snapshot: CardSnapshot, policy: dict[str, Any]) -> bool:
        """Publish only for the history on which this decision was made."""
        with self.db(write=True) as db:
            return db.execute(
                "UPDATE card_sessions SET record_json=json_set(record_json,'$.auto_context',json(?)) "
                "WHERE session_key=? AND generation=? AND lifecycle='open' AND view_epoch=? AND last_seq=?",
                (json_text(policy), snapshot.session_key, snapshot.generation, snapshot.view_epoch, snapshot.last_seq),
            ).rowcount == 1

    def update_record(self, source: str, session_id: str, changes: dict[str, Any]) -> None:
        """Control-plane metadata is separate from immutable historical facts."""
        key = session_key(source, session_id)
        with self.db(write=True) as db:
            row = db.execute("SELECT record_json FROM card_sessions WHERE session_key=?", (key,)).fetchone()
            if row is None:
                raise CardConflictError("CardStream session does not exist")
            record = {**json.loads(row[0]), **changes}
            db.execute("UPDATE card_sessions SET record_json=?,updated_at=? WHERE session_key=?",
                       (json_text(record), utc_now(), key))

    def observe_usage(self, snapshot, *, request_id: str, estimated: int, actual: int, items=None) -> None:
        """Calibration is evidence about this exact request, never a RAW rewrite."""
        if (snapshot.history.meter_key != self.meter.key or not request_id
                or type(estimated) is not int or estimated < 1
                or type(actual) is not int or actual < 0):
            raise ValueError("Usage calibration requires an exact model/request snapshot")
        snapshot_id = snapshot.snapshot_id
        if items is not None:
            snapshot_id = hashlib.sha256(json_text([snapshot_id, [
                item.model_dump(mode="json", exclude_none=True) for item in items
            ]]).encode("utf-8")).hexdigest()
        key = request_calibration_key(self.meter.key, self.meter.calibration_scope,
                                      snapshot.items() if items is None else items)
        with self.db(write=True) as db:
            values = (request_id, snapshot_id, key, estimated, actual)
            old = db.execute("SELECT request_id,snapshot_id,meter_key,estimated_tokens,actual_tokens "
                             "FROM card_meter_observations WHERE request_id=?", (request_id,)).fetchone()
            if old and tuple(old) != values:
                raise CardConflictError("同一 Provider 请求的 usage 不能关联另一快照")
            db.execute("INSERT OR IGNORE INTO card_meter_observations VALUES(?,?,?,?,?,?)",
                       (*values, utc_now()))

    def calibrated_tokens(self, estimated: int, *, items=()) -> int:
        import math
        key = request_calibration_key(self.meter.key, self.meter.calibration_scope, items)
        with self.db() as db:
            rows = db.execute("SELECT estimated_tokens,actual_tokens FROM card_meter_observations "
                              "WHERE meter_key=? ORDER BY observed_at DESC LIMIT 64",
                              (key,)).fetchall()
        # Never lower a conservative estimate on the strength of cache billing
        # or one incomplete upstream usage report.
        scale = max([1.0, *(actual / predicted for predicted, actual in rows)])
        return math.ceil(estimated * scale)
