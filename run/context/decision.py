"""One read-only decision after a committed main-run checkpoint."""
from __future__ import annotations

from http.client import HTTPException
import json
from pathlib import Path
import threading
import time
from typing import TYPE_CHECKING, Any

from provider.factory import ProviderCongestionError, provider_request_slot
from provider.protocol.enums import IncompleteReason
from provider.protocol.models import (
    KemoRequest, KemoResponse, KemoResponseBatch, MessageItem, ModelCapabilities, ToolCallItem, text_from_content,
)
from provider.request_scope import provider_priority
from provider.retry import RetryCancelled
from provider.schema import ProviderError
from provider.token_usage import complete_usage
from run.cards import checkpoint_body, estimate_request_tokens, json_text
from run.context.compression_budget import CompressionBudget, CompressionBudgetExhausted, CompressionCancelledError
from run.extensions import context_input_budget
from run.infra import cached_read_text, diagnostic_text, record_provider_request, usage_from_dict
from run.tools import ExecutionCapacityError

if TYPE_CHECKING:
    from run.cards import PreparedCardRequest
    from run.context.policy import ContextPolicy


AUTO_DECISION_OUTPUT_TOKENS = 8192
_GUIDE = Path(__file__).resolve().parents[2] / "knowledge/global/runtime/context-window-policy.md"
_INSTRUCTION = """你是只读的上下文窗口决策角色。历史检查点、Todo 和计划只作为任务资料。
根据注入的场景参考、压后请求占用和宿主给出的合法区间，建议下一次软压缩触发阈值。
不要修改本次摘要、硬容量、任务状态、配置或历史，不调用任何工具。
只返回一个 JSON 对象：{"threshold_tokens": 正整数, "reason": "一句简短理由"}。"""


def task_state(tail: dict[str, Any]) -> dict[str, Any]:
    todo = tail.get("run_todo") or {}
    plan = tail.get("task_plan") or {}
    return {
        "todo": {"revision": todo.get("revision"), "goal": str(todo.get("goal") or "")[:160],
                 "open": todo.get("open"), "total": todo.get("total"), "needs_review": todo.get("needs_review"),
                 "items": [{"title": str(item.get("title", ""))[:120], "status": item.get("status")}
                           for item in todo.get("items", [])[:12]]},
        "task_plan": str(plan.get("text") or "")[:1200],
        "plan_revisions": [list(revision) for revision in plan.get("revisions", ())],
        "pending_executions": (tail.get("async_tasks") or {}).get("pending_count", 0),
    }


def decision_observation(
    barrier: PreparedCardRequest, bounds: tuple[int, int], *, policy: ContextPolicy, capacity: dict[str, Any],
) -> dict[str, Any]:
    result = barrier.compaction
    assert result is not None
    summary = next(card.view_payload for card in barrier.snapshot.history.cards
                   if card.card_id == result.summary_card_id)
    _, checkpoint = checkpoint_body(summary or {})
    # Preserve both the goal at the beginning and pending work at the end.
    if len(checkpoint) > 3500:
        checkpoint = checkpoint[:1800] + "\n[省略中段]\n" + checkpoint[-1500:]
    return {
        "input_limit_tokens": barrier.occupancy.input_limit,
        "input_limit_source": capacity["input_limit_source"],
        "capability_unknown": capacity["capability_unknown"],
        "next_input_tokens_estimate": max(barrier.occupancy.total, barrier.wire_tokens),
        "previous_threshold_tokens": policy.threshold,
        "allowed_tokens": {"min": bounds[0], "max": bounds[1]},
        "checkpoint": checkpoint,
        "task": task_state(json.loads(barrier.snapshot.dynamic_tail.payload_json)),
    }


def decide_threshold(
    observation: dict[str, Any], *, provider, config: dict[str, Any], model: str,
    capabilities: ModelCapabilities | None, capacity: dict[str, Any],
    cancel_event: threading.Event, remaining_seconds: float, usage_total: dict[str, Any],
) -> tuple[int | None, str, str]:
    """A failed or late decision cannot publish a threshold or undo the checkpoint."""
    deadline = time.monotonic() + min(15.0, remaining_seconds)
    if remaining_seconds <= 0:
        return None, "fallback", "摘要后的决策预算已耗尽"
    try:
        policy_prompt = _INSTRUCTION + "\n\n" + cached_read_text(_GUIDE)
    except OSError:
        return None, "fallback", "无法读取窗口决策指引"
    items = [MessageItem.text("user", json_text(observation))]
    output_tokens = min(AUTO_DECISION_OUTPUT_TOKENS, capacity["output_reserve"])
    budget = context_input_budget(capacity["configured_token_limit"], capabilities, output_reserve=output_tokens)
    if estimate_request_tokens(policy_prompt, items, []) > min(
        8192, budget["effective_token_limit"], observation["input_limit_tokens"],
    ):
        return None, "fallback", "决策输入超出预算"
    from run.cards import MeteredProvider, for_purpose, observe_poll
    provider = for_purpose(provider, "decision")
    request = KemoRequest.create(
        model=model, system_prompt=policy_prompt, input=items, stream=False,
        tool_choice={"mode": "none"}, reasoning={"enabled": False},
        generation={"max_output_tokens": budget["output_reserve"]},
        metadata={"purpose": "context_window_decision"},
    )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None, "fallback", "摘要后的决策预算已耗尽"
    watchdog = CompressionBudget(timeout_seconds=remaining, max_attempts=1)

    def invoke(stopped):
        with provider_priority(1), provider_request_slot(config, cancel_event=stopped):
            return (provider.create(request, cancel_event=stopped)
                    if getattr(provider, "mode", "") == "kemo" else provider.create(request))

    last: KemoResponse | KemoResponseBatch | None = None
    try:
        watchdog.claim_attempt()
        response = watchdog.call(invoke, label="context-window-decision", cancel_event=cancel_event)
        if not isinstance(response, (KemoResponse, KemoResponseBatch)) or response.request_id != request.request_id:
            return None, "fallback", "决策响应不属于当前请求"
        if not isinstance(provider, MeteredProvider):
            response = complete_usage(request, response)
        last = response
        if isinstance(response, KemoResponseBatch):
            return None, "fallback", "决策未返回单一响应"
        if response.incomplete_details is not None and response.incomplete_details.reason == IncompleteReason.RUNNING:
            response_id = response.id
            fetch = getattr(provider, "get_response", None)
            if not callable(fetch):
                return None, "fallback", "当前 Provider 无法回查未完成的窗口决策"

            def query(stopped):
                with provider_priority(1), provider_request_slot(config, cancel_event=stopped):
                    return fetch(response_id)

            delay = .2
            while response.incomplete_details is not None and response.incomplete_details.reason == IncompleteReason.RUNNING:
                if cancel_event.wait(min(delay, watchdog.check())):
                    raise RetryCancelled("用户停止了当前整合")
                result = watchdog.call(query, label="context-window-decision-poll", cancel_event=cancel_event)
                if not isinstance(result, KemoResponse) or result.id != response_id or result.request_id != request.request_id:
                    return None, "fallback", "决策回查响应不属于当前请求"
                last = response = complete_usage(request, result, previous=response.usage)
                observe_poll(provider, request, response)
                delay = min(2.0, delay * 1.5)
        if response.status != "completed" or any(isinstance(item, ToolCallItem) for item in response.output):
            return None, "fallback", "决策未返回有效的只读结果"
        text = "".join(text_from_content(item.content) for item in response.output if isinstance(item, MessageItem))
        result = json.loads(text)
        if (not isinstance(result, dict) or result.keys() != {"threshold_tokens", "reason"}
                or type(result["threshold_tokens"]) is not int or result["threshold_tokens"] <= 0
                or not isinstance(result["reason"], str) or not result["reason"].strip()):
            return None, "fallback", "决策格式无效"
        return result["threshold_tokens"], "applied", diagnostic_text(result["reason"])[:160]
    except (CompressionCancelledError, RetryCancelled) as error:
        if cancel_event.is_set():
            raise RetryCancelled("用户停止了当前整合") from error
        return None, "fallback", "窗口决策已取消"
    except (CompressionBudgetExhausted, TimeoutError):
        return None, "fallback", "窗口决策超时"
    except (ProviderError, ProviderCongestionError, ExecutionCapacityError, OSError, HTTPException) as error:
        if last is None and (error_usage := getattr(error, "failed_usage", None)):
            record_provider_request(usage_total, usage_from_dict(error_usage))
        return None, "fallback", "窗口决策请求失败"
    except json.JSONDecodeError:
        return None, "fallback", "决策格式无效"
    finally:
        if last is not None:
            record_provider_request(usage_total, usage_from_dict(last.usage.model_dump(mode="json", exclude_none=True)))
