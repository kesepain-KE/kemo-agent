"""Oldest-contiguous-prefix compaction with a single atomic commit point."""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, replace
import math
from typing import Any, Callable

from run.cards.errors import CardCompactionError
from run.cards.meter import CardMeter
from run.cards.models import (
    Card, CardSnapshot, CompactionBatch, json_text, text_only_user_payload, user_content, validate_summary,
)
from run.cards.store import CardStore


# A summary must stay usable. The retired fixed 256-token reserve forced a
# 360:1 compression on long sessions, which no model can satisfy, so the
# reserve is now a proportional slice of the history target with both bounds.
SUMMARY_RESERVE_RATIO = .15
SUMMARY_RESERVE_MIN = 1024
SUMMARY_RESERVE_MAX = 16_384
USER_MESSAGE_RETAIN_BUDGET = 20_000
FIRST_USER_ANCHOR_MAX_TOKENS = 2_000


def default_summary_reserve(target: int) -> int:
    """Usable summary budget for a history target, never below the floor."""
    if target < 1:
        return 1
    return min(max(int(target * SUMMARY_RESERVE_RATIO), SUMMARY_RESERVE_MIN),
               SUMMARY_RESERVE_MAX)


def history_compression_target(history_tokens: int, ratio: float, soft_history_tokens: int | None) -> int:
    base = history_tokens if soft_history_tokens is None else min(history_tokens, soft_history_tokens)
    return math.floor(base * ratio)


def select_batch(
    snapshot: CardSnapshot, ratio: float = .3, *, summary_reserve: int | None = None,
    max_history_tokens: int | None = None, soft_history_tokens: int | None = None,
    target_tokens: int | None = None,
    meter: CardMeter | None = None, first_user: Card | None = None, retain_after_seq: int = 0,
    advance_checkpoint: bool = False, full_history: bool = False,
) -> CompactionBatch:
    if not 0 < ratio < 1:
        raise ValueError("token_compression_ratio must be strictly between zero and one")
    if not snapshot.cards or snapshot.history_tokens < 1:
        raise CardCompactionError("No effective history is available for compression")
    meter = meter or CardMeter()
    target = (history_compression_target(snapshot.history_tokens, ratio, soft_history_tokens)
              if target_tokens is None else target_tokens)
    hard_limit = snapshot.history_tokens - 1
    if max_history_tokens is not None:
        if type(max_history_tokens) is not int or max_history_tokens < 1:
            raise ValueError("max_history_tokens must be a positive integer")
        target = min(target, max_history_tokens)
        hard_limit = min(hard_limit, max_history_tokens)
    if summary_reserve is None:
        summary_reserve = default_summary_reserve(target)
    if type(summary_reserve) is not int or summary_reserve < 1:
        raise ValueError("summary_reserve must be a positive integer")
    # Never demand more summary room than the whole target can afford.
    reserve = min(summary_reserve, max(1, target))
    cards = snapshot.cards
    first_user = first_user or next((card for card in cards if card.raw_kind == "user_text"), None)
    tokens = [0]
    starts: dict[str, int] = {}
    closed = []
    latest_user = -1
    cover = 1
    for index, card in enumerate(cards):
        tokens.append(tokens[-1] + card.view_tokens)
        if card.view_kind == "summary" or card.seq <= retain_after_seq:
            cover = index + 1
        if card.view_kind == "user_text":
            latest_user = index
            if card.raw_level == "initial":
                starts.setdefault(card.integration_id, index)
        elif card.view_kind == "agent_text" and card.raw_level == "final" and card.integration_id in starts:
            closed.append(starts.pop(card.integration_id))

    if first_user is not None and first_user.seq < cards[-1].seq:
        cover = max(cover, bisect_left(cards, first_user.seq + 1, key=lambda card: card.seq) + 1)
    if retain_after_seq:
        current = bisect_left(cards, retain_after_seq + 1, key=lambda card: card.seq)
        if current == len(cards):
            raise CardCompactionError("当前尝试尚无可压缩的新历史")
        cover = max(cover, current + 1)
    tail_limit = min(hard_limit, soft_history_tokens) if soft_history_tokens is not None else hard_limit
    desired = min(len(cards), bisect_left(tokens, snapshot.history_tokens - target + reserve, lo=cover))
    ends = {(card.integration_id, card.tool_call_id): i for i, card in enumerate(cards)
            if card.view_kind == "tool_result"}
    paired_through = [-1]
    for index, card in enumerate(cards):
        if index and card.view_kind == "tool_call" and cards[index - 1].view_kind == "agent_text" and (
                cards[index - 1].integration_id == card.integration_id):
            paired_through[-1] = max(paired_through[-1], index)
        end = ends.get((card.integration_id, card.tool_call_id), -1) if card.view_kind == "tool_call" else -1
        paired_through.append(max(paired_through[-1], end))
    while paired_through[desired] >= desired:
        desired = paired_through[desired] + 1
    last_pair = next(
        (i for i in range(len(cards) - 1, -1, -1)
         if cards[i].view_kind == "tool_call" and ends.get((cards[i].integration_id, cards[i].tool_call_id), -1) > i),
        -1,
    )
    while last_pair > 0 and paired_through[last_pair] >= last_pair:
        last_pair -= 1
    # Preserving two recent turns, including the current one, takes precedence
    # over hitting the exact ratio as long as the protected tail fits.
    turns = sorted((*closed, *starts.values()))
    recent_cutoffs = [
        cut for cut in (*turns[-2:], latest_user, last_pair)
        if cover <= cut <= desired and paired_through[cut] < cut
    ]

    fallback = None
    cutoffs = (len(cards),) if full_history else (*recent_cutoffs, desired, len(cards))
    for cutoff in dict.fromkeys(cutoffs):
        prefix = cards[:cutoff]
        # A deferred Auto recheck needs new history, not a rewrite of the existing summary.
        if advance_checkpoint and prefix[-1].view_kind == "summary":
            continue
        suffix = snapshot.history_tokens - tokens[cutoff]
        limit = tail_limit if cutoff in recent_cutoffs else hard_limit
        if suffix + reserve > limit:
            continue
        budget = min(FIRST_USER_ANCHOR_MAX_TOKENS, limit - suffix - reserve)
        anchor = None
        if first_user is not None and first_user.seq < prefix[-1].seq:
            anchor = _retain_user(first_user, budget, meter, truncate=True)
        retained = [anchor] if anchor is not None else []
        remaining = suffix + sum(card.view_tokens for card in retained)
        budget = min(USER_MESSAGE_RETAIN_BUDGET - (anchor.view_tokens if anchor else 0),
                     max(0, min(target, limit) - remaining - reserve))
        for card in reversed(prefix[:-1]):
            if budget < 8:
                break
            if (card.view_kind != "user_text" or card.seq <= retain_after_seq
                    or (first_user and card.card_id == first_user.card_id)):
                continue
            if kept := _retain_user(card, budget, meter):
                retained.append(kept)
                budget -= kept.view_tokens
                remaining += kept.view_tokens
        batch = CompactionBatch(
            snapshot, prefix, max(min(target, limit), remaining + reserve), limit,
            tuple(sorted(retained, key=lambda card: card.seq)),
        )
        if batch.summary_limit >= meter.tokens("summary", batch.summary_payload({"checkpoint": "x"})):
            if anchor is not None or first_user is None or first_user.seq > prefix[-1].seq:
                return batch
            fallback = fallback or batch
    if fallback is not None:
        return fallback
    raise CardCompactionError(
        "History is too small to admit a valid summary: "
        f"history={snapshot.history_tokens} target={target} reserve={reserve}")


def _retain_user(card: Card, budget: int, meter: CardMeter, *, truncate: bool = False) -> Card | None:
    if budget < 8:
        return None
    restoring = not card.token_active or card.view_kind != "user_text"
    payload = card.raw_payload if restoring or truncate else card.view_payload or {}
    view = text_only_user_payload(payload)
    current = card.view_payload_json
    size = card.view_tokens if not restoring and json_text(view) == current else meter.tokens("user_text", view)
    if size > budget:
        if not truncate:
            return None
        content = user_content(view)
        text = ("\n".join(block["text"] for block in content if block.get("type") == "text")
                if isinstance(content, list) else content)
        marker = "\n[首条原话过长；完整内容可查阅历史]\n"
        low, high, size = 0, len(text), budget + 1
        while low <= high:
            count = (low + high) // 2
            end = count // 2
            candidate = {"text": text[:count - end] + marker + (text[-end:] if end else "")}
            measured = meter.tokens("user_text", candidate)
            if measured <= budget:
                view, size, low = candidate, measured, count + 1
            else:
                high = count - 1
        if size > budget:
            return None
    encoded = json_text(view)
    if not restoring and encoded == current:
        return card
    return replace(card, view_kind="user_text", view_payload_json=encoded, view_tokens=size,
                   token_active=True, absorbed_by=None, view_revision=card.view_revision + 1,
                   meter_key=meter.key)


@dataclass(frozen=True, slots=True)
class CompactionResult:
    snapshot: CardSnapshot
    before_tokens: int
    after_tokens: int
    absorbed_count: int
    summary_card_id: str
    usage: dict[str, Any]
    latency_ms: int = 0


def compact(
    store: CardStore, source: str, session_id: str, *,
    summarize: Callable[[CompactionBatch], Any], ratio: float = .3,
    snapshot: CardSnapshot | None = None,
    max_history_tokens: int | None = None,
    validate_snapshot: Callable[[CardSnapshot], None] | None = None,
) -> CompactionResult:
    """No mutation until a valid candidate exists; failures leave the old VIEW."""
    snapshot = snapshot or store.snapshot(source, session_id)
    batch = select_batch(snapshot, ratio, max_history_tokens=max_history_tokens,
                         meter=store.meter, first_user=store.first_user(snapshot))
    return compact_batch(store, batch, summarize=summarize, validate_snapshot=validate_snapshot)


def compact_batch(
    store: CardStore, batch: CompactionBatch, *, summarize: Callable[[CompactionBatch], Any],
    validate_snapshot: Callable[[CardSnapshot], None] | None = None,
    retire_native: str = "",
) -> CompactionResult:
    minimum = store.meter.tokens("summary", batch.summary_payload({"checkpoint": "x"}))
    if batch.summary_limit < minimum:
        raise CardCompactionError(
            f"摘要预算不足以容纳最小结构：{batch.summary_limit}<{minimum}")
    candidate = summarize(batch)
    value = candidate.data if hasattr(candidate, "data") else candidate
    try:
        validate_summary(value)
        # Full-history target, including the untouched suffix, is checked in store.
        after = store.replace_prefix(batch, value, validate_snapshot=validate_snapshot, retire_native=retire_native)
    except ValueError as error:
        failure = CardCompactionError(str(error))
        failure.compression_usage = dict(getattr(candidate, "usage", {}) or {})
        failure.compression_latency_ms = int(getattr(candidate, "latency_ms", 0))
        raise failure from error
    except Exception as error:
        setattr(error, "compression_usage", dict(getattr(candidate, "usage", {}) or {}))
        setattr(error, "compression_latency_ms", int(getattr(candidate, "latency_ms", 0)))
        raise
    return CompactionResult(
        after, batch.snapshot.history_tokens, after.history_tokens, batch.absorbed_count,
        batch.host.card_id, dict(getattr(candidate, "usage", {}) or {}),
        int(getattr(candidate, "latency_ms", 0)),
    )
