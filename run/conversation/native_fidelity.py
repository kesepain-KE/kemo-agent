"""Run-local native replay for the opt-in DeepSeek v1 preview.

Authoritative batches never enter an extra RAW/VIEW payload. Committed CardStream
events still own chronology and execution; this sidecar only projects matching
accepted responses when their full visible tool receipts are available.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from provider.adapters.context_fidelity import FEATURE, MAX_REPLAY_BYTES, invalid, turn_metadata
from provider.protocol.models import Item, KemoResponse, ToolCallItem, ToolResultItem
from run.cards.assembly import DynamicTail, RequestSnapshot, protocol_items
from run.cards.meter import estimate_items_tokens
from run.cards.models import Card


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
        self.fixed: tuple[str, str] | None = None
        self.replay_bytes = 0

    def accept(self, response: KemoResponse) -> None:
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
                                 status=response.status)
        if expected != raw:
            raise invalid("invalid_native_envelope")
        if set(calls) & self.calls.keys() or self.native_ids.intersection(ids.values()):
            raise invalid("native_call_identity_conflict")
        size = sum(len(item.model_dump_json(exclude_none=True).encode("utf-8")) for item in response.output)
        if self.replay_bytes + size > MAX_REPLAY_BYTES:
            raise invalid("native_replay_capacity_exceeded")
        self.replay_bytes += size
        self.scope = scope
        self.response_model = response.model
        self.batches[response.id] = _Batch(response, turn)
        self.calls.update(dict.fromkeys(calls, response.id))
        self.native_ids.update(ids.values())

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
        fixed = (snapshot.system_prompt, snapshot.schema_json)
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
        self.fixed = (snapshot.system_prompt, snapshot.schema_json)
        if snapshot.dynamic_tail != self.last_tail:
            tail = snapshot.dynamic_tail
            self.sent_tails.setdefault(snapshot.history.last_seq, []).append(tail)
            self.last_tail = tail
        extension: dict[str, Any] = {"version": 1, "turns": [batch.turn for batch in self.batches.values() if batch.turn]}
        if self.scope is not None:
            extension["scope"] = self.scope
        return {FEATURE: extension}
