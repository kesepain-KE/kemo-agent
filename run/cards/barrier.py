"""The automatic compression barrier immediately before a Provider request."""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
import math
from typing import TYPE_CHECKING, Any, Callable

from provider.protocol.models import Item
from run.cards.assembly import DynamicTail, RequestSnapshot
from run.cards.compaction import CompactionResult, compact_batch, history_compression_target, select_batch
from run.cards.errors import CardCapacityError, CardCompactionError
from run.cards.meter import (
    RequestOccupancy, estimate_items_tokens, estimate_request_tokens, estimate_tokens,
)
from run.cards.models import CompactionBatch, json_text
from run.cards.store import CardStore
from run.context import compression_threshold

if TYPE_CHECKING:
    from run.context import ContextPolicy


@dataclass(frozen=True, slots=True)
class PreparedCardRequest:
    snapshot: RequestSnapshot
    occupancy: RequestOccupancy
    wire_tokens: int
    compaction: CompactionResult | None = None
    compaction_error: Exception | None = None
    items: tuple[Item, ...] = ()
    estimated_tokens: int = 0
    compression_threshold: int | None = 0
    compression_target_tokens: int = 0
    auto_rechecked: bool = False


def compression_history_budget(
    occupancy: RequestOccupancy, ratio: float, soft_threshold: int | None,
) -> tuple[int | None, int]:
    soft = None if soft_threshold is None else max(0, soft_threshold - occupancy.fixed_occupancy)
    target = min(history_compression_target(occupancy.history_tokens, ratio, soft_threshold),
                 max(0, occupancy.input_limit - occupancy.fixed_occupancy))
    return soft, target


def prepare_request(
    store: CardStore, source: str, session_id: str, *,
    system_prompt: str, dynamic_tail: Callable[[], dict[str, Any]],
    tools: list[dict[str, Any]], input_limit: int, summarize=None,
    ratio: float = .3, trigger_ratio: float = .8, force_compact: bool = False,
    skip_preventative: bool = False, max_active_context_tokens: int = 0,
    context_policy: ContextPolicy | None = None,
    retain_after_seq: int = 0,
    virtual_items=(), transport: str = "", model: str = "",
    project: Callable[[RequestSnapshot], tuple[list[Item], int]] | None = None,
    check_cancel: Callable[[], None] | None = None,
    on_compaction_start: Callable[[dict[str, Any]], None] | None = None,
    allow_compaction: bool = True, retire_native: str = "",
) -> PreparedCardRequest:
    """Synchronous appends have already committed RAW and initial VIEW together.

    The SQL snapshot is transactional; the dynamic payload is copied as JSON.
    Neither callbacks nor new arrivals can mutate the returned request snapshot.
    Compaction has its own Provider request and never recursively enters here.
    """
    history = store.snapshot(source, session_id)
    if history.meter_key != store.meter.key:
        history = store.remeter(source, session_id)
    tail = DynamicTail(json.dumps(dynamic_tail(), ensure_ascii=False, separators=(",", ":"),
                                  allow_nan=False))
    schema = json_text(tools)
    virtual_json = json_text([item.model_dump(mode="json", exclude_none=True) for item in virtual_items])
    fixed_tokens = estimate_tokens(system_prompt) if system_prompt else 0
    dynamic_tokens = estimate_tokens(tail.items()[0].model_dump(mode="json")) if tail.items() else 0
    if virtual_json != "[]":
        dynamic_tokens += estimate_items_tokens(virtual_items)
    schema_tokens = estimate_tokens(tools) if tools else 0

    def render(snapshot):
        request = RequestSnapshot(snapshot, system_prompt, tail, schema, virtual_json, transport, model)
        items, history_tokens = project(request) if project is not None else (request.items(), snapshot.history_tokens)
        return request, items, history_tokens

    _, fixed_items, _ = render(replace(history, cards=(), history_tokens=0))
    if project is not None:
        # An empty history isolates the exact projection's noncompressible input.
        dynamic_tokens = estimate_items_tokens(fixed_items)

    def measure(snapshot):
        request, items, history_tokens = render(snapshot)
        occupancy = RequestOccupancy(fixed_tokens, history_tokens, dynamic_tokens, schema_tokens, input_limit)
        estimated = estimate_request_tokens(system_prompt, items, tools)
        wire = store.calibrated_tokens(estimated, items=items)
        return request, occupancy, wire, items, estimated

    def require_fit(snapshot):
        _, measured, wire, _, _ = measure(snapshot)
        measured.require_capacity()
        if wire > input_limit:
            raise CardCapacityError(
                f"完整请求超过输入容量：{wire}>{input_limit}；候选摘要未提交，原始卡片保持不变")
        if check_cancel is not None:
            check_cancel()

    request, occupancy, wire_tokens, items, estimated = measure(history)
    occupancy.require_fixed_capacity()
    fixed_wire = store.calibrated_tokens(estimate_request_tokens(system_prompt, fixed_items, tools), items=fixed_items)
    if fixed_wire >= input_limit:
        raise CardCapacityError(
            f"校准后的固定上下文、动态尾部和工具 Schema 已占满输入容量：{fixed_wire}>={input_limit}")
    result = None
    failure = None
    fits = occupancy.total <= input_limit and wire_tokens <= input_limit
    if context_policy is None:
        threshold = compression_threshold(input_limit, trigger_ratio, max_active_context_tokens)
        history_cap = threshold if max_active_context_tokens else None
    else:
        threshold, history_cap = context_policy.threshold, context_policy.history_cap
    soft, target = compression_history_budget(occupancy, ratio, history_cap)
    used = max(occupancy.total, wire_tokens)
    auto_rechecked = (
        not force_compact and not skip_preventative and fits and context_policy is not None and bool(history.cards)
        and context_policy.recheck_due(used, history.cards[-1].seq)
    )
    preventative = (not skip_preventative and threshold is not None and used > threshold) or auto_rechecked
    if not allow_compaction and (force_compact or not fits):
        raise CardCapacityError("native_compaction_required")
    if allow_compaction and history.cards and (force_compact or not fits or preventative):
        scale = store.calibrated_tokens(1_000_000, items=items) / 1_000_000
        available = min(input_limit - occupancy.fixed_occupancy,
                        math.floor((input_limit - fixed_wire) / scale))
        target = min(target, available)
        empty_summary = {"checkpoint": "x"}
        minimum = store.meter.tokens("summary", empty_summary)
        # A high fixed prefix can cross the trigger even with an irreducibly
        # small history. Do not break an otherwise valid request with a summary
        # that cannot possibly fit its own JSON structure.
        if force_compact or not fits or target >= minimum:
            def plan() -> CompactionBatch:
                limit = available
                first = store.first_user(history)
                while limit >= minimum:
                    batch = select_batch(history, ratio, max_history_tokens=limit, soft_history_tokens=soft,
                                         target_tokens=target, meter=store.meter, first_user=first,
                                         retain_after_seq=retain_after_seq, advance_checkpoint=auto_rechecked,
                                         full_history=bool(retire_native))
                    payload = batch.summary_payload(empty_summary)
                    floor = store.meter.tokens("summary", payload)
                    _, _, minimum_wire, _, _ = measure(replace(
                        history, cards=(*batch.retained, batch.summary_card(payload, floor),
                                        *history.cards[len(batch.cards):]),
                        history_tokens=floor + batch.remaining_tokens,
                    ))
                    # Also budget for detached receipts and the actual message envelope.
                    capped = batch.remaining_tokens + floor + math.floor((input_limit - minimum_wire) / scale) - 1
                    if capped >= limit:
                        return batch
                    limit = capped
                raise CardCapacityError("剩余输入容量不足以容纳结构化摘要；原 VIEW 保持不变")

            try:
                if summarize is None:
                    raise CardCapacityError("需要压缩历史，但未配置 CardStream 摘要器")
                batch = plan()
                if on_compaction_start is not None:
                    on_compaction_start({"history_tokens_before": history.history_tokens,
                                         "absorbed_cards": batch.absorbed_count})
                result = compact_batch(store, batch, summarize=summarize, validate_snapshot=require_fit,
                                       retire_native=retire_native)
            except Exception as error:
                from run.context import CompressionBudgetExhausted
                from provider.retry import transient
                if (force_compact or not fits or getattr(error, "still_running", False)
                        or not (isinstance(error, (CardCompactionError, CardCapacityError,
                                                  CompressionBudgetExhausted)) or transient(error))):
                    raise
                history = store.snapshot(source, session_id)
                require_fit(history)
                request, occupancy, wire_tokens, items, estimated = measure(history)
                failure = error
            if result is not None:
                request, occupancy, wire_tokens, items, estimated = measure(result.snapshot)
    occupancy.require_capacity()
    if wire_tokens > input_limit:
        raise CardCapacityError(
            f"适配后请求超出输入容量：{wire_tokens}>{input_limit}，未截断原始卡片或工具参数")
    _, target = compression_history_budget(occupancy, ratio, history_cap)
    return PreparedCardRequest(request, occupancy, wire_tokens, result, failure, tuple(items), estimated,
                               threshold, target, auto_rechecked)
