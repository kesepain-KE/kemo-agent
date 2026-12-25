"""Private typed native reasoning batches, outside the public CardStream views."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import sqlite3
from typing import TYPE_CHECKING, Any

from run.cards.errors import CardConflictError
from run.cards.models import json_text

if TYPE_CHECKING:
    from run.cards.execution import IntegrationStore

_MAX_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class NativeReplayCheckpoint:
    state: dict[str, Any]
    batches: tuple[dict[str, Any], ...]


def _encode(value: dict[str, Any]) -> tuple[str, str, int]:
    text = json_text(value)
    payload = text.encode("utf-8")
    return text, hashlib.sha256(payload).hexdigest(), len(payload)


def _decode(text: str, digest: str) -> dict[str, Any]:
    if len(text.encode("utf-8")) > _MAX_BYTES or not hmac.compare_digest(
        hashlib.sha256(text.encode("utf-8")).hexdigest(), digest
    ):
        raise CardConflictError("native_replay_checkpoint_integrity")
    value = json.loads(text)
    if not isinstance(value, dict):
        raise CardConflictError("native_replay_checkpoint_invalid")
    return value


def append_native_batch(
    integration: IntegrationStore, *, state: dict[str, Any], response: dict[str, Any],
    ordinal: int, accepted_seq: int, continuation_required: bool,
) -> None:
    """Atomically bind an immutable batch and checkpoint to an ACK.

    A durable batch is not evidence that any tool ran. The runtime projector
    still requires committed CardStream call and terminal receipt cards before
    reconstructing any causal native turn after recovery.
    """
    state_text, state_digest, state_size = _encode(state)
    item_text, item_digest, size = _encode(response)
    response_id = response.get("id")
    if not isinstance(response_id, str) or not response_id:
        raise CardConflictError("native_replay_checkpoint_invalid")
    with integration.store.db(write=True) as db:
        row = integration._row(db)
        if row["response_closed"] or not row["model_request_inflight"]:
            raise CardConflictError("native_replay_checkpoint_not_inflight")
        existing = db.execute(
            "SELECT count(*),coalesce(sum(length(cast(item_json AS BLOB))),0) "
            "FROM card_reasoning_batches WHERE integration_id=?", (integration.id,),
        ).fetchone()
        if ordinal != existing[0]:
            raise CardConflictError("native_replay_checkpoint_out_of_order")
        if state_size + size + existing[1] > _MAX_BYTES:
            raise CardConflictError("native_replay_checkpoint_capacity_exceeded")
        db.execute(
            "INSERT INTO card_native_checkpoints VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(integration_id) DO UPDATE SET "
            "accepted_seq=excluded.accepted_seq,state_json=excluded.state_json,digest=excluded.digest",
            (integration.id, integration.key, row["generation"], accepted_seq, state_text, state_digest),
        )
        try:
            db.execute(
                "INSERT INTO card_reasoning_batches VALUES(?,?,?,?,?)",
                (integration.id, ordinal, response_id, item_text, item_digest),
            )
        except sqlite3.IntegrityError:
            raise CardConflictError("native_replay_checkpoint_duplicate") from None
        integration.request_finished(
            accepted_seq=accepted_seq, continuation_required=continuation_required, transaction=db,
        )


def load_native_checkpoint(
    integration: IntegrationStore, *, expected_ack: tuple[int, bool] | None = None,
) -> NativeReplayCheckpoint | None:
    """For live recovery, check the ACK and the payload in one read snapshot."""
    with integration.store.db() as db:
        row = integration._row(db)
        if expected_ack is not None and (
            row["response_closed"] or row["model_request_inflight"]
            or (row["acknowledged_seq"], row["continuation_required"]) != expected_ack
        ):
            return None
        header = db.execute(
            "SELECT * FROM card_native_checkpoints WHERE integration_id=? AND session_key=? AND generation=?",
            (integration.id, integration.key, row["generation"]),
        ).fetchone()
        if header is None:
            return None
        if row["model_request_inflight"] or header["accepted_seq"] != row["acknowledged_seq"]:
            raise CardConflictError("native_replay_checkpoint_not_acknowledged")
        rows = db.execute(
            "SELECT ordinal,response_id,item_json,digest FROM card_reasoning_batches "
            "WHERE integration_id=? ORDER BY ordinal", (integration.id,),
        ).fetchall()
        if not rows:
            raise CardConflictError("native_replay_checkpoint_invalid")
        state = _decode(header["state_json"], header["digest"])
        result = []
        for ordinal, batch in enumerate(rows):
            payload = _decode(batch["item_json"], batch["digest"])
            if ordinal != batch["ordinal"] or payload.get("id") != batch["response_id"]:
                raise CardConflictError("native_replay_checkpoint_integrity")
            result.append(payload)
        return NativeReplayCheckpoint(state, tuple(result))


def save_agent_replay(db, integration: IntegrationStore, seq: int, state: dict[str, Any] | None) -> bool:
    """Retire the previous segment only when its successor closes in the same transaction."""
    row = integration._row(db)
    db.execute("DELETE FROM card_native_checkpoints WHERE session_key=? AND generation=?",
               (integration.key, row["generation"]))
    if not state:
        return False
    text, digest, size = _encode({"agent_replay": state, "integration": integration.id,
                                  "generation": row["generation"], "seq": seq})
    if size > _MAX_BYTES:
        return False
    db.execute("INSERT INTO card_native_checkpoints VALUES(?,?,?,?,?,?)",
               (integration.id, integration.key, row["generation"], seq, text, digest))
    return True


def load_agent_replay(store, key: str, integration_id: str, generation: str, seq: int) -> dict[str, Any] | None:
    with store.db() as db:
        row = db.execute("SELECT state_json,digest FROM card_native_checkpoints WHERE session_key=? "
                         "AND integration_id=? AND generation=? AND accepted_seq=?",
                         (key, integration_id, generation, seq)).fetchone()
        if row is None:
            return None
        data = _decode(row[0], row[1])
        if (data.get("integration"), data.get("generation"), data.get("seq")) != (integration_id, generation, seq):
            raise CardConflictError("agent_replay_checkpoint_mismatch")
        return data["agent_replay"]


def switch_unstarted_native(integration: IntegrationStore, *, allow_text_history: bool = False) -> bool:
    """Only plain, completed replies without native state are safe to reuse for media."""
    with integration.store.db(write=True) as db:
        row = integration._row(db)
        if row["acknowledged_seq"] or db.execute(
            "SELECT 1 FROM card_native_checkpoints WHERE integration_id=? UNION ALL "
            "SELECT 1 FROM context_cards c LEFT JOIN card_native_checkpoints n USING(integration_id) "
            "WHERE c.session_key=? AND c.raw_kind!='user_text' AND NOT ("
            "? AND c.integration_id!=? AND c.raw_kind='agent_text' AND c.raw_level IS 'final' "
            "AND c.view_revision=1 AND n.integration_id IS NULL) LIMIT 1",
            (integration.id, integration.key, allow_text_history, integration.id),
        ).fetchone():
            return False
        retire_native_checkpoint(db, integration.key, row["generation"], integration.id, "")
        return True


def retire_native_checkpoint(db, key: str, generation: str, owner: str, summary_id: str) -> None:
    transition = {"mode": "summary", "summary_card_id": summary_id} if summary_id else {"mode": "ordinary"}
    changed = db.execute(
        "UPDATE card_integrations SET record_json=json_set(record_json,'$.native_transition',json(?)) "
        "WHERE integration_id=? AND session_key=? AND generation=? AND model_request_inflight=0 "
        "AND response_closed=0 AND NOT EXISTS (SELECT 1 FROM card_tool_executions "
        "WHERE integration_id=? AND execution_live=1)",
        (json_text(transition), owner, key, generation, owner),
    )
    if changed.rowcount != 1:
        raise CardConflictError("原生续接仍有未结束的执行或整合已变化")
    db.execute("DELETE FROM card_native_checkpoints WHERE integration_id=? AND session_key=? AND generation=?",
               (owner, key, generation))
