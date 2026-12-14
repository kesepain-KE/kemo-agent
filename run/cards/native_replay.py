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


def load_native_checkpoint(integration: IntegrationStore) -> NativeReplayCheckpoint | None:
    with integration.store.db() as db:
        row = integration._row(db)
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
