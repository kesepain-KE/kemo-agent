"""Private native reasoning batch projection for the opt-in DeepSeek path.

Authoritative batches never enter an extra RAW/VIEW payload. Committed CardStream
events still own chronology and execution; this sidecar only projects matching
accepted responses when their full visible tool receipts are available.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import re
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from provider.adapters.context_fidelity import FEATURE, MAX_REPLAY_BYTES, invalid, turn_metadata
from provider.protocol.models import Item, KemoResponse, ToolCallItem, ToolResultItem
from provider.request_pool import RequestCancelled
from provider.retry import RetryCancelled
from run.cards import (
    Card, CardError, DynamicTail, RequestSnapshot, append_native_batch, estimate_items_tokens,
    json_text, load_native_checkpoint, protocol_items,
)

if TYPE_CHECKING:
    from run.cards import IntegrationStore


@dataclass(frozen=True, slots=True)
class _Batch:
    response: KemoResponse
    turn: dict[str, Any] | None


class NativeFidelity:
    def __init__(self, integration_id: str) -> None:
        self.integration_id = integration_id
        self.scope: str | None = None
        self.response_model: str | None = None
        self.batches: dict[str, _Batch] = {}
        self.calls: dict[str, str] = {}
        self.native_ids: set[str] = set()
        self.sent_tails: dict[int, list[DynamicTail]] = {}
        self.last_tail: DynamicTail | None = None
        self.fixed: str | None = None
        self.replay_bytes = 0

    def accept(self, response: KemoResponse, *, checkpoint: Callable[[], None] | None = None) -> None:
        raw = response.extensions.get(FEATURE)
        if not isinstance(raw, dict) or set(raw) != {"version", "scope", "turns"}:
            raise invalid("native_replay_handshake_missing")
        if type(raw["version"]) is not int or raw["version"] != 1:
            raise invalid("invalid_native_envelope")
        scope = raw["scope"]
        if not isinstance(scope, str) or not 1 <= len(scope) <= 512 or (self.scope and scope != self.scope):
            raise invalid("reasoning_scope_mismatch")
        turns = raw["turns"]
        if not isinstance(turns, list) or len(turns) > 1:
            raise invalid("invalid_native_envelope")
        if self.response_model is not None and response.model != self.response_model:
            raise invalid("reasoning_scope_mismatch")
        if response.id in self.batches:
            raise invalid("native_call_identity_conflict")
        turn = turns[0] if turns else None
        if turns and not isinstance(turn, dict):
            raise invalid("invalid_native_envelope")
        ids = turn.get("tool_ids") if isinstance(turn, dict) else {}
        if (not isinstance(ids, dict)
                or any(not isinstance(key, str) or not isinstance(value, str) for key, value in ids.items())):
            raise invalid("invalid_native_envelope")
        calls = [item.call_id for item in response.output if isinstance(item, ToolCallItem)]
        # The exact DTO references are checked again here, before tool side effects.
        expected = turn_metadata(response.output, ids, scope, finish="tool_calls" if calls else "stop",
                                 status=response.status,
                                 reasoning_empty=isinstance(turn, dict) and turn.get("reasoning_empty") is True)
        if expected != raw:
            raise invalid("invalid_native_envelope")
        if set(calls) & self.calls.keys() or self.native_ids.intersection(ids.values()):
            raise invalid("native_call_identity_conflict")
        size = sum(len(item.model_dump_json(exclude_none=True).encode("utf-8")) for item in response.output)
        if self.replay_bytes + size > MAX_REPLAY_BYTES:
            raise invalid("native_replay_capacity_exceeded")
        # Publish the validated batch only after the durable ACK succeeds.
        if checkpoint is not None:
            checkpoint()
        self.replay_bytes += size
        self.scope = scope
        self.response_model = response.model
        self.batches[response.id] = _Batch(response, turn)
        self.calls.update(dict.fromkeys(calls, response.id))
        self.native_ids.update(ids.values())

    @staticmethod
    def _fixed_digest(snapshot: RequestSnapshot) -> str:
        return hashlib.sha256(json_text([snapshot.system_prompt, snapshot.schema_json]).encode("utf-8")).hexdigest()

    @classmethod
    def restore(cls, integration: IntegrationStore) -> NativeFidelity:
        checkpoint = load_native_checkpoint(integration)
        if checkpoint is None:
            raise invalid("native_replay_checkpoint_missing")
        return cls._from_checkpoint(integration.id, checkpoint.state, checkpoint.batches)

    @classmethod
    def _from_checkpoint(
        cls, integration_id: str, state: dict[str, Any], batches: tuple[dict[str, Any], ...],
    ) -> NativeFidelity:
        digest = state.get("fixed_digest")
        tails = state.get("tails")
        if (
            set(state) != {"version", "fixed_digest", "tails"}
            or type(state.get("version")) is not int or state["version"] != 1
            or not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None
            or not isinstance(tails, list)
        ):
            raise invalid("native_replay_checkpoint_invalid")
        replay = cls(integration_id)
        replay.fixed = digest
        prior_seq = -1
        try:
            for entry in tails:
                if (not isinstance(entry, list) or len(entry) != 2
                        or type(entry[0]) is not int or entry[0] < 0 or entry[0] <= prior_seq
                        or not isinstance(entry[1], list) or not entry[1]):
                    raise ValueError
                seq, payloads = entry
                group = []
                for payload in payloads:
                    if not isinstance(payload, str) or not isinstance(json.loads(payload), dict):
                        raise ValueError
                    group.append(DynamicTail(payload))
                replay.sent_tails[seq] = group
                replay.last_tail = group[-1]
                prior_seq = seq
            for response in batches:
                replay.accept(KemoResponse.model_validate(response))
        except (ValidationError, ValueError, TypeError):
            raise invalid("native_replay_checkpoint_invalid") from None
        return replay

    def accept_and_checkpoint(
        self, integration: IntegrationStore, response: KemoResponse, *,
        snapshot: RequestSnapshot, continuation_required: bool,
    ) -> None:
        if integration.id != self.integration_id:
            raise invalid("native_replay_checkpoint_invalid")
        fixed = self._fixed_digest(snapshot)
        if self.fixed is not None and fixed != self.fixed:
            raise invalid("prefix_incompatible")
        seq = snapshot.history.last_seq
        tail = snapshot.dynamic_tail
        tails = self.sent_tails.copy()
        if tail != self.last_tail:
            tails[seq] = [*tails.get(seq, ()), tail]

        ordinal = len(self.batches)
        attempted = False

        def state() -> dict[str, Any]:
            return {
                "version": 1,
                "fixed_digest": fixed,
                "tails": [[key, [part.payload_json for part in group]] for key, group in tails.items()],
            }

        def checkpoint() -> None:
            nonlocal attempted
            payload = response.model_dump(mode="json", exclude_none=True)
            attempted = True
            append_native_batch(
                integration, state=state(), response=payload,
                ordinal=ordinal, accepted_seq=seq, continuation_required=continuation_required,
            )

        try:
            self.accept(response, checkpoint=checkpoint)
            self.fixed, self.sent_tails, self.last_tail = fixed, tails, tail
        except (CardError, RetryCancelled, RequestCancelled, MemoryError):
            raise
        except Exception:
            if not attempted:
                raise
            # COMMIT may have succeeded even if append or local publication raised.
            # Never retry the write or claim another response with the same ID.
            saved = load_native_checkpoint(integration, expected_ack=(seq, continuation_required))
            if saved is None or len(saved.batches) != ordinal + 1 or json_text(saved.state) != json_text(state()):
                raise
            prior = [batch.response for batch in self.batches.values()][:ordinal]
            expected = [item.model_dump(mode="json", exclude_none=True) for item in [*prior, response]]
            if json_text(saved.batches) != json_text(expected):
                raise
            restored = self._from_checkpoint(integration.id, saved.state, saved.batches)
            self.__dict__.update(vars(restored))

    def _batch_for_card(self, card: Card) -> str | None:
        if card.integration_id != self.integration_id:
            raise invalid("native_legacy_history_unsupported")
        if card.view_kind == "agent_text":
            response_id = (card.view_payload or {}).get("response_id")
            return response_id if isinstance(response_id, str) else None
        if card.view_kind in {"tool_call", "tool_result"} and card.tool_call_id is not None:
            return self.calls.get(card.tool_call_id)
        return None

    def _batch_items(self, batch: _Batch, cards: tuple[Card, ...]) -> list[Item]:
        calls = [item for item in batch.response.output if isinstance(item, ToolCallItem)]
        saved_calls: dict[str, Card] = {}
        receipts: dict[str, Card] = {}
        texts: list[Card] = []
        for card in cards:
            if card.view_kind == "tool_call":
                if card.tool_call_id is None or card.tool_call_id in saved_calls:
                    raise invalid("native_call_identity_conflict")
                saved_calls[card.tool_call_id] = card
            elif card.view_kind == "tool_result":
                if ((card.view_payload or {}).get("execution") or {}).get("execution_live"):
                    continue  # Only committed terminal receipts are native results.
                if card.tool_call_id is None or card.tool_call_id in receipts:
                    raise invalid("native_tool_result_missing_or_out_of_order")
                receipts[card.tool_call_id] = card
            elif card.view_kind == "agent_text":
                texts.append(card)
        if len(texts) != 1 or (cards[0] != texts[0]):
            raise invalid("native_replay_missing")
        if set(saved_calls) != {item.call_id for item in calls} or saved_calls.keys() != receipts.keys():
            raise invalid("native_tool_result_missing_or_out_of_order")
        paired: list[Item] = []
        for call in calls:
            raw, receipt = saved_calls[call.call_id], receipts[call.call_id]
            card_payload = raw.view_payload or {}
            if (card_payload.get("name") != call.name
                    or card_payload.get("arguments") != call.arguments):
                raise invalid("native_call_identity_conflict")
            converted = protocol_items((raw, receipt))
            if len(converted) != 2 or not isinstance(result := converted[1], ToolResultItem):
                raise invalid("native_tool_result_missing_or_out_of_order")
            paired.append(result.model_copy(update={"call_id": call.call_id}))
        return [*batch.response.output, *paired]

    @staticmethod
    def _tail_items(tail: DynamicTail, seq: int, position: int) -> list[Item]:
        # A recurring revision at a later position must not repeat its canonical ID.
        return [item.model_copy(update={"id": f"msg_cf_tail_{seq}_{position}_{tail.revision}"})
                for item in tail.items()]

    def project(self, snapshot: RequestSnapshot) -> tuple[list[Item], int]:
        cards = snapshot.history.cards
        if snapshot.virtual_items_json != "[]":
            raise invalid("native_virtual_input_unsupported")
        fixed = self._fixed_digest(snapshot)
        if self.last_tail is not None and self.last_tail != snapshot.dynamic_tail:
            old = json.loads(self.last_tail.payload_json)
            new = json.loads(snapshot.dynamic_tail.payload_json)
            if (old.get("memory_version") != new.get("memory_version")
                    or (old.get("memory_fact_replacements") and old.get("memory_fact_replacements") != new.get("memory_fact_replacements"))
                    or ("invalid_memory" in old and "invalid_memory" not in new)
                    or set(old.get("invalid_memory") or ()) != set(new.get("invalid_memory") or ())):
                raise invalid("memory_prefix_changed")
        if self.fixed is not None and fixed != self.fixed:
            raise invalid("prefix_incompatible")
        if not cards:
            # The barrier renders an empty history to isolate the fixed cost.
            return (self._tail_items(snapshot.dynamic_tail, 0, 0)
                    if snapshot.dynamic_tail != self.last_tail else []), 0
        result: list[Item] = []
        i = 0
        seen = set()
        for card in cards:
            if card.integration_id != self.integration_id:
                raise invalid("native_legacy_history_unsupported")
            if card.view_kind in {"summary", None} or card.view_revision != 1:
                raise invalid("native_compaction_required")
        while i < len(cards):
            card = cards[i]
            if card.view_kind == "user_text":
                result.extend(protocol_items((card,)))
                i += 1
            else:
                key = self._batch_for_card(card)
                if key is None or key not in self.batches or key in seen:
                    raise invalid("native_legacy_history_unsupported")
                j = i + 1
                while j < len(cards) and self._batch_for_card(cards[j]) == key:
                    j += 1
                if any(part.seq in self.sent_tails for part in cards[i:j - 1]):
                    raise invalid("prefix_incompatible")
                result.extend(self._batch_items(self.batches[key], cards[i:j]))
                seen.add(key)
                card = cards[j - 1]
                i = j
            for position, tail in enumerate(self.sent_tails.get(card.seq, ())):
                result.extend(self._tail_items(tail, card.seq, position))
        if seen != self.batches.keys():
            raise invalid("native_replay_missing")
        history_tokens = estimate_items_tokens(result)
        if snapshot.dynamic_tail != self.last_tail:
            position = len(self.sent_tails.get(snapshot.history.last_seq, ()))
            result.extend(self._tail_items(snapshot.dynamic_tail, snapshot.history.last_seq, position))
        return result, history_tokens

    def request_extensions(self, snapshot: RequestSnapshot) -> dict[str, Any]:
        extension: dict[str, Any] = {"version": 1, "turns": [batch.turn for batch in self.batches.values() if batch.turn]}
        if self.scope is not None:
            extension["scope"] = self.scope
        return {FEATURE: extension}
