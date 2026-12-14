"""Opt-in DeepSeek Chat preview envelope; no changes to the Kemo 2.0 item schemas."""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from provider.protocol.errors import CapabilityError
from provider.protocol.models import KemoRequest, MessageItem, ReasoningItem, ToolCallItem, ToolResultItem
from provider.schema import ChatRequest
from provider.tool_arguments import parse_tool_arguments

FEATURE = "kemo_context_fidelity"
MAX_REPLAY_BYTES = 1024 * 1024


def invalid(category: str) -> CapabilityError:
    # Do not attach the rejected envelope, raw values or vendor reply to errors.
    return CapabilityError(category, path=f"extensions.{FEATURE}")


def turn_metadata(
    output: list[Any], native: dict[str, str], scope: str, *, finish: str, status: str,
    reasoning_empty: bool = False,
) -> dict[str, Any] | None:
    if status not in {"completed", "requires_action"}:
        return None
    if finish not in {"stop", "tool_calls"} or (finish == "tool_calls") != (status == "requires_action"):
        raise invalid("upstream_terminal_mismatch")
    thoughts = [item for item in output if isinstance(item, ReasoningItem)]
    messages = [item for item in output if isinstance(item, MessageItem)]
    calls = [item for item in output if isinstance(item, ToolCallItem)]
    if not thoughts and not calls and not reasoning_empty:
        if not messages:
            raise invalid("upstream_terminal_mismatch")
        return {"version": 1, "scope": scope, "turns": []}
    if reasoning_empty:
        if thoughts:
            raise invalid("invalid_native_envelope")
    elif len(thoughts) != 1 or not thoughts[0].content or thoughts[0].provider_state is not None:
        raise invalid("reasoning_replay_missing")
    if not calls and not messages:
        raise invalid("upstream_terminal_mismatch")
    if (len(messages) > 1
            or set(native) != {call.call_id for call in calls}
            or len(set(native.values())) != len(native)
            or any(not 0 < len(value) <= 512 for value in native.values())):
        raise invalid("native_call_identity_conflict")
    turn: dict[str, Any] = {"tool_ids": native}
    if reasoning_empty:
        turn["reasoning_empty"] = True
    else:
        turn["reasoning_item_id"] = thoughts[0].id
    if messages:
        turn["message_item_id"] = messages[0].id
    return {"version": 1, "scope": scope, "turns": [turn]}


@dataclass(frozen=True, slots=True)
class NativeProjection:
    call_ids: dict[str, str]
    empty_anchors: frozenset[str] = frozenset()


def native_projection(request: KemoRequest, envelope: object, *, scope: str) -> NativeProjection:
    """Accept only complete contiguous Chat turns and exact available raw arguments."""
    if (not isinstance(envelope, dict) or set(envelope) - {"version", "scope", "turns"}
            or type(envelope.get("version")) is not int or envelope["version"] != 1
            or not isinstance(envelope.get("turns"), list)):
        raise invalid("invalid_native_envelope")
    turns = envelope["turns"]
    if ("scope" in envelope and envelope["scope"] != scope) or (turns and envelope.get("scope") != scope):
        raise invalid("reasoning_scope_mismatch")
    by_id = {item.id: i for i, item in enumerate(request.input)}
    seen_positions: set[int] = set()
    originals: dict[str, str] = {}
    original_ids: set[str] = set()
    empty_anchors: set[str] = set()
    size = 0
    for entry in turns:
        if (not isinstance(entry, dict)
                or set(entry) - {"reasoning_item_id", "reasoning_empty", "message_item_id", "tool_ids"}
                or not isinstance(entry.get("tool_ids"), dict)):
            raise invalid("invalid_native_envelope")
        ids = entry["tool_ids"]
        message_id = entry.get("message_item_id")
        empty = entry.get("reasoning_empty") is True
        if "reasoning_empty" in entry and (not empty or "reasoning_item_id" in entry):
            raise invalid("invalid_native_envelope")
        if empty:
            if "message_item_id" in entry:
                if not isinstance(message_id, str):
                    raise invalid("invalid_native_envelope")
                start = by_id.get(message_id, -1)
            else:
                # An object's map order is not authoritative; the typed batch is.
                start = next((i for i, item in enumerate(request.input)
                              if isinstance(item, ToolCallItem) and item.call_id in ids), -1)
            if start < 0 or start in seen_positions:
                raise invalid("invalid_native_envelope")
            empty_anchors.add(request.input[start].id)
            pos = start
        else:
            reasoning_id = entry.get("reasoning_item_id")
            if not isinstance(reasoning_id, str):
                raise invalid("invalid_native_envelope")
            start = by_id.get(reasoning_id, -1)
            if start < 0 or start in seen_positions:
                raise invalid("invalid_native_envelope")
            reasoning = request.input[start]
            if not isinstance(reasoning, ReasoningItem) or not reasoning.content or reasoning.provider_state is not None:
                raise invalid("reasoning_replay_missing")
            size += len(reasoning.content.encode("utf-8"))
            pos = start + 1
        if "message_item_id" in entry:
            if (pos >= len(request.input) or not isinstance(message_id, str)
                    or request.input[pos].id != message_id
                    or not isinstance(message := request.input[pos], MessageItem) or message.role != "assistant"):
                raise invalid("invalid_native_envelope")
            pos += 1
        calls: list[ToolCallItem] = []
        while pos < len(request.input) and isinstance(call := request.input[pos], ToolCallItem):
            assert isinstance(call, ToolCallItem)
            calls.append(call)
            pos += 1
        if (set(ids) != {call.call_id for call in calls}
                or (not calls and message_id is None)):
            raise invalid("native_call_identity_conflict")
        for expected in calls:
            native = ids[expected.call_id]
            if (not isinstance(native, str) or not 0 < len(native) <= 512
                    or native in original_ids or expected.call_id in originals):
                raise invalid("native_call_identity_conflict")
            if (pos >= len(request.input) or not isinstance(result := request.input[pos], ToolResultItem)
                    or result.call_id != expected.call_id or result.name != expected.name):
                raise invalid("native_tool_result_missing_or_out_of_order")
            checked = parse_tool_arguments(expected.arguments_raw)
            if expected.parse_error or checked.parse_error or checked.arguments != expected.arguments:
                raise invalid("native_tool_arguments_mismatch")
            size += len((expected.arguments_raw or "").encode("utf-8"))
            originals[expected.call_id] = native
            original_ids.add(native)
            pos += 1
        positions = set(range(start, pos))
        if positions & seen_positions:
            raise invalid("invalid_native_envelope")
        seen_positions.update(positions)
    if size > MAX_REPLAY_BYTES:
        raise invalid("native_replay_capacity_exceeded")
    if any(isinstance(item, (ReasoningItem, ToolCallItem, ToolResultItem))
           and i not in seen_positions for i, item in enumerate(request.input)):
        raise invalid("reasoning_replay_missing")
    return NativeProjection(originals, frozenset(empty_anchors))


def to_native_wire(request: ChatRequest, ids: dict[str, str]) -> ChatRequest:
    seen_calls = set()
    seen_results = set()
    out = []
    for original in request.messages:
        message = {**original}
        if "tool_calls" in message:
            calls = []
            for call in message["tool_calls"]:
                call_id = call["id"]
                if call_id not in ids or call_id in seen_calls or not isinstance(message.get("reasoning_content"), str):
                    raise invalid("native_call_identity_conflict")
                calls.append({**call, "id": ids[call_id]})
                seen_calls.add(call_id)
            message["tool_calls"] = calls
        if message.get("role") == "tool":
            call_id = message["tool_call_id"]
            if call_id not in seen_calls or call_id in seen_results:
                raise invalid("native_tool_result_missing_or_out_of_order")
            message["tool_call_id"] = ids[call_id]
            seen_results.add(call_id)
        out.append(message)
    if seen_calls != set(ids) or seen_results != set(ids):
        raise invalid("native_tool_result_missing_or_out_of_order")
    return replace(request, messages=out, native_fidelity=True)
