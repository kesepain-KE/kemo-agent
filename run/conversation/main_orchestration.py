"""CardStream main runtime: event commits, request barrier and real completion.

No window loading, round selection, terminal history copying or legacy context
recovery participates in this path. A Provider response is an input to the
integration state machine, not its completion authority.
"""
from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from events import RunEvent, error_event
from provider.protocol.models import (
    MessageItem, ToolCallItem,
)
from provider.retry import RetryCancelled, RetryManager
from provider.token_usage import reported_token_fields
from run.agents import TaskCoordinator, delivery
from run.cards import (
    CardMeter, CardStore, IntegrationStore, estimate_request_tokens,
)
from run.config import (
    DEFAULT_AGENT_TIMEOUT_SECONDS, build_prompt_bundle, load_config, read_dynamic_tail, refresh_memory_prompt_bundle,
    task_plan_auto_accept_on_timeout,
)
from run.extensions import (
    MediaInputHost, context_input_budget, model_output_token_limit, resolve_reasoning_selection,
)
from run.infra import EngineError, new_usage_total, record_provider_request, usage_from_dict
from run.memory import MemoryStore, memory_extraction_mode
from run.retry import (
    AttemptToolDedup,
    HOST_CONTROL_EXCEPTIONS,
)
from run.tasks import (
    PlanStore, delivered_time_plan_writes, detect_task_plan_creation_boundary,
    task_plan_creation_batch, time_plan_writes,
)
from run.conversation.todo import TodoPolicy, TodoStore
from run.tools import (
    ConsecutiveIdenticalToolCallTracker, ConsecutiveToolFailureTracker,
    STOP_CLEANUP_SECONDS, ShellInbox, ToolRegistry, ToolRuntime, apply_runtime_tool_policy,
    invalid_tool_name, response_invalid_tool_arguments_error,
    system_prompt_with_tool_argument_repair, tool_argument_repair_hint, tool_call_signature,
    validate_tool_call_batch,
)
from run.conversation.guidance import GuidanceInput, GuidanceMailbox, next_order, normalize_guidance
from run.conversation.guidance_runtime import (
    InterruptGuidance, advance_queued_guidance, guidance_failure_details, prepare_guidance,
)
from run.conversation.media_routing import prepare_provider_request
from run.conversation.provider_exchange import ProviderResponseError, exchange
from run.conversation.provider_events import is_context_length_exceeded
from run.conversation.request_input import content_display, request_content_blocks
from run.conversation.request_diagnostics import provider_request_diagnostic, build_conversation_request
from run.conversation.runtime_helpers import (
    close_mailbox as _close, drain as _drain, native_tools as _native_tools,
    positive as _positive, build_failure_metadata, response_payloads,
    call_is_explicitly_async as _call_is_explicitly_async,
    observed_exchange, account_compression_failure, prepare_runtime_request, request_context_snapshot,
    configure_tool_call, record_tool_result, settle_tool_without_execution, runtime_dynamic_tail,
    wait_for_dependencies,
)

def run_conversation(request, *, root: Path, provider_factory, tool_registry_factory,
                     cancel_event: threading.Event):
    user, source, session_id = (request[key].strip() for key in ("user", "source", "session_id"))
    run_id = str(request.get("run_id") or "run_" + uuid4().hex)
    resume_id = str(request.get("_resume_decision_integration") or "")
    integration_id = resume_id or "integration_" + uuid4().hex
    channel = request.get("_guidance_queue")
    integration = tool_runtime = coordinator = shell = media = todo = None
    approval_timeout_plan_id = None
    finished = False
    cleanup_attempted = False
    request_inflight = False
    compression_started: dict[str, Any] = {}
    consumed_guidance: list[dict] = []
    pending_guidance: list[tuple[int, Any]] = []
    delayed_guidance: list[tuple[int, GuidanceInput]] = []
    interrupt_guidance: list[InterruptGuidance] = []
    preparing_guidance: list[Any] = []
    guidance_seqs: dict[str, int] = {}
    usage_total = new_usage_total()
    all_text, all_reasoning, tool_records = [], [], []
    observed_text, observed_reasoning = [], []
    request_diagnostics = []
    context_stats: dict[str, Any] = {
        "engine": "cardstream", "storage": "cards.sqlite3", "provider_latency": 0,
        "compression_latency": 0, "compression_input_tokens": 0, "compression_output_tokens": 0,
    }
    final_payload = None
    overflow_attempts = overflow_wire = 0
    overflow_error = None
    preventative_retry_at = 0.0
    started = time.monotonic()
    try:
        compress_only = bool(request.get("compress_only"))
        content_blocks = [] if compress_only else request_content_blocks(request)
        if not resume_id and not compress_only and not content_blocks and not request.get("uploaded_files"):
            raise EngineError("请求必须包含非空 prompt、content[] 或 uploaded_files")
        config = load_config(user, root)
        configured_provider = config.get("provider") or {}
        store = CardStore(root, user, meter=CardMeter.for_model(
            str(configured_provider.get("type") or ""), str(configured_provider.get("model") or "")))
        state = store.ensure_session(source, session_id)
        if state["meter_key"] != store.meter.key:
            store.remeter(source, session_id)
        candidate_integration = IntegrationStore(store, source, session_id, integration_id)
        resumed_record = candidate_integration.resume_decisions() if resume_id else None
        if resumed_record is None:
            candidate_integration.start()
        else:
            request.update(resumed_record["decision_checkpoint"])
            run_id = str(request.get("run_id") or (resumed_record.get("todo_board") or {}).get("run_id") or run_id)
            usage_total.update(resumed_record.get("usage") or {})
        request["run_id"] = run_id
        integration = candidate_integration
        tool_runtime = ToolRuntime(integration, cancel_event=cancel_event)
        bind_owned_stop = request.get("_bind_owned_stop")
        if resume_id:
            tool_runtime.restore_decisions()
            if callable(bind_owned_stop):
                bind_owned_stop(tool_runtime.cancel_decisions)
        if cancel_event.is_set():
            raise RetryCancelled("用户停止了当前整合")
        prepared = prepare_provider_request(
            request, base=root, user=user, source=source, session_id=session_id,
            content_blocks=content_blocks,
            dependencies=SimpleNamespace(provider_factory=provider_factory), cancel_event=cancel_event,
        )
        config, runtime, provider = prepared.config, prepared.runtime_provider, prepared.provider
        actual_meter = CardMeter.for_model(str(runtime.get("type") or ""), str(runtime.get("model") or ""))
        if store.meter != actual_meter:
            # The tokenizer/meter key is intentionally shared across models;
            # only usage-derived safety calibration follows the active route.
            store.meter = actual_meter
        if store.snapshot(source, session_id).meter_key != actual_meter.key:
            store.remeter(source, session_id)
        settings, tool_settings = config.get("agents") or {}, config.get("tools") or {}
        argument_repairs = tool_settings.get("invalid_tool_arguments_retries", 2)
        if type(argument_repairs) is not int or not 0 <= argument_repairs <= 5:
            raise EngineError("tools.invalid_tool_arguments_retries 必须为 0..5 的整数")
        output_reserve = _positive(settings, "output_reserve", 10000)
        reasoning = resolve_reasoning_selection(config, runtime, provider, cancel_event=cancel_event)
        max_output_tokens = model_output_token_limit(
            reasoning.capabilities,
            configured=(_positive(runtime, "max_tokens", output_reserve)
                        if runtime.get("max_tokens") is not None else None),
        )
        capacity = context_input_budget(
            _positive(settings, "token_limit", 1000000), reasoning.capabilities,
            output_reserve=min(output_reserve, max_output_tokens) if max_output_tokens else output_reserve,
        )
        input_limit = capacity["effective_token_limit"]
        output_reserve = capacity["output_reserve"]
        context_stats.update(capacity)
        ratio = settings.get("token_compression_ratio", .3)
        if isinstance(ratio, bool) or not isinstance(ratio, (float, int)) or not 0 < ratio < 1:
            raise EngineError("agents.token_compression_ratio 必须在 0 和 1 之间")
        retry = RetryManager(max_retries=(config.get("provider_runtime") or {}).get("max_retries", 5))
        if request.get("_auto_retry") is False:
            retry = RetryManager(max_retries=0)
        todo_policy = (TodoPolicy.from_config(config) if not compress_only
                       and source in {"web", "app", "cli"} and not request.get("_task_plan_id") else None)
        todo_enabled = todo_policy is not None and todo_policy.enabled
        registry = (apply_runtime_tool_policy(tool_registry_factory(root, user), config, allow_run_todo=todo_enabled)
                    if tool_settings.get("enabled", True) else ToolRegistry({}))
        todo = TodoStore(integration, run_id, todo_policy) if todo_enabled and "todo" in registry.tools else None
        if (todo_policy and todo_policy.enabled and todo_policy.mode == "strict"
                and (todo is None or "shell" not in registry.tools)):
            raise EngineError("严格 Todo 需要当前主对话获准使用 todo 和 shell 工具")
        if resumed_record and resumed_record.get("todo_board") and todo is None:
            raise EngineError("恢复的 Run 有未结算的 Todo，但当前配置不允许使用 Todo")
        failures = ConsecutiveToolFailureTracker(
            _positive(config.get("history") or {}, "consecutive_tool_fail_limit", 5))
        identical = ConsecutiveIdenticalToolCallTracker(
            _positive(tool_settings, "consecutive_identical_call_limit", 3))
        seen = AttemptToolDedup()
        call_iterations, live_signatures = {}, {}
        async_execution_ids: set[str] = set()
        prior = []
        if resume_id:
            # Restore duplicate protection from execution facts, including
            # known completed side effects preceding the question. No tool is
            # invoked again to rebuild its result.
            with store.db() as db:
                prior = db.execute(
                    "SELECT t.*,c.raw_payload FROM card_tool_executions t "
                    "LEFT JOIN context_cards c ON c.session_key=? AND c.seq=t.last_result_seq "
                    "WHERE t.integration_id=? ORDER BY t.rowid", (integration.key, integration.id),
                ).fetchall()
            for execution in prior:
                original = json.loads(execution["original_call"])
                name, arguments = original["name"], original["arguments"]
                seen.check(name, arguments, identical)
                if execution["execution_live"]:
                    live_signatures[tool_call_signature(name, arguments)] = execution["execution_id"]
                    if _call_is_explicitly_async(SimpleNamespace(name=name, arguments=arguments)):
                        async_execution_ids.add(execution["execution_id"])
                elif execution["raw_payload"]:
                    payload = json.loads(execution["raw_payload"])["result"]
                    seen.remember(name, arguments, payload, 0,
                                  retain_failure_for_retry=execution["status"] == "failed")
        memory = MemoryStore(root, user, config)
        bundle = build_prompt_bundle(root, user, config, plugin_manifests=registry.plugin_manifests,
                                     memory_store=memory, source=source, session_id=session_id)
        memory_revision = (memory.prompt_revision()
                           if bundle.diagnostics["memory_prompt_injection"] else None)
        request["_cardstream_integration_id"] = integration_id
        request["_cardstream_generation"] = integration.generation
        request["_cardstream_meter_key"] = store.meter.key
        coordinator = TaskCoordinator(root, user, source, session_id, run_id, request)
        if callable(bind_owned_stop):
            def stop_owned():
                try:
                    try:
                        tool_runtime.cancel_decisions()
                    finally:
                        coordinator.request_stop()
                finally:
                    if approval_timeout_plan_id is not None:
                        PlanStore(root, user).disarm_approval_timeout(approval_timeout_plan_id)

            bind_owned_stop(stop_owned)
        shell = ShellInbox(root, user, source, session_id, root_task_id=coordinator.id)
        descriptors = prepared.uploaded_descriptors
        prompt = content_display(content_blocks)
        media = MediaInputHost(
            root=root, user=user, scope=("main", source, session_id, run_id), state={},
            config=config, runtime_provider=runtime, provider=provider, session_id=session_id,
            known=descriptors, user_text=prompt, cancel_event=cancel_event,
            input_limit=input_limit, visible_asset_ids=prepared.direct_asset_ids,
            # An executor-managed step can inherit the original chat's source.
            allow_unlisted_paths=(
                source in {"web", "cli"} and request.get("_task_plan_mode") != "executor_managed"
            ),
        )
        virtual_media = []
        if prepared.provider_media:
            virtual_media.append(MessageItem.text("user",
                "[本次模型请求已携带用户输入的原生媒体，请现在直接读取；"
                "无需等待最终回复或下一条用户消息。对应 RAW 中的资产引用。]"))
            virtual_media[-1] = virtual_media[-1].model_copy(update={
                "content": [*virtual_media[-1].content, *prepared.provider_media],
            })
        if not compress_only and not resume_id:
            store.append(source, session_id, integration_id, "user_text", {
                "text": prompt, "content": [block.model_dump(mode="json", exclude_none=True)
                                              for block in prepared.durable_user_content_blocks],
                "attachments": prepared.history_attachments,
                "metadata": {**copy.deepcopy(request.get("_user_metadata") or {}),
                             **({"task_plan_id": request["_task_plan_id"]} if request.get("_task_plan_id") else {})},
            }, level="initial", event_key=f"{integration_id}:initial",
                expected_generation=integration.generation)

        def persist_guidance(values, *, steer=False):
            normalized = [item for raw in values if (item := normalize_guidance(raw)) is not None]
            if not normalized:
                return normalized
            seqs = {}
            with store.db(write=True) as db:
                for item in normalized:
                    item.id = item.id or "guidance_" + uuid4().hex
                    if item.id in guidance_seqs or item.id in seqs:
                        continue
                    safe_detail = guidance_failure_details([item], "received")[0]
                    card = store.append(source, session_id, integration_id, "user_text", {
                        "text": item.text or item.display_text,
                        "attachments": safe_detail["uploaded_files"], "guidance_id": item.id,
                    }, level="guidance", event_key=f"{integration_id}:guidance:{item.id}",
                        expected_generation=integration.generation, transaction=db)
                    seqs[item.id] = card.seq
                if steer and todo is not None and seqs:
                    todo.steer(max(seqs.values()), transaction=db)
            guidance_seqs.update(seqs)
            return normalized

        def append_guidance(values):
            nonlocal final_payload
            if not values:
                return
            # Keep dequeued inputs owned even if a RAW write fails.
            normalized = [item for raw in values if (item := normalize_guidance(raw)) is not None]
            preparing_guidance.extend(normalized)
            if final_payload is not None:
                store.append(source, session_id, integration_id, "agent_text", final_payload, level="interim")
                final_payload = None
            persist_guidance(normalized, steer=True)
            prepared_guidance = prepare_guidance(
                normalized, root=root, user=user, source=source, session_id=session_id, config=config,
                runtime_provider=runtime, provider=provider, cancel_event=cancel_event,
                known_descriptors=descriptors,
            )
            descriptors.extend(prepared_guidance.uploaded_descriptors)
            media.visible_asset_ids.update(prepared_guidance.direct_asset_ids)
            for original, item, message in zip(
                normalized, prepared_guidance.inputs, prepared_guidance.messages, strict=True,
            ):
                pending_guidance.append((guidance_seqs[item.id], item))
                preparing_guidance.remove(original)
                blocks = message.get("content")
                if isinstance(blocks, list):
                    # The guidance text is already durably present in the
                    # CardStream user_text card included by prepare_request.
                    # Keep only native provider media in the transient tail;
                    # otherwise one guidance is sent twice in this request,
                    # then once again on every later historical request.
                    media_blocks = [
                        block for block in blocks
                        if isinstance(block, dict) and block.get("type") != "text"
                    ]
                    if media_blocks:
                        virtual_media.append(MessageItem.model_validate({
                            "id": "msg_guidance_media_" + uuid4().hex,
                            "role": "user", "content": [{
                                "type": "text", "text":
                                "[本次模型请求已携带运行中新增的原生媒体，请现在直接读取；"
                                f"无需等待最终回复或下一条用户消息。guidance_id={item.id}]",
                            }, *media_blocks],
                        }))

        def metadata(status, **extra):
            snapshot = store.snapshot(source, session_id)
            return {
                "user": user, "source": source, "session_id": session_id, "run_id": run_id,
                "integration_id": integration_id, "status": status,
                "committed": True, "cancelled": status == "cancelled",
                "text": final_payload["text"] if status == "completed" and final_payload else "".join(all_text),
                "reasoning": "".join(all_reasoning),
                "final_item_ids": [item["id"] for item in (final_payload or {}).get("provider_output", [])
                                   if item["type"] == "message"] if status == "completed" else [],
                "tool_calls": dispatched, "usage": copy.deepcopy(usage_total),
                "context": {**context_stats, **capacity, "last_seq": snapshot.last_seq,
                            "history_tokens": snapshot.history_tokens,
                            "view_epoch": snapshot.view_epoch, "cards_active": len(snapshot.cards),
                            "summary": {"exists": any(card.view_kind == "summary" for card in snapshot.cards)}},
                "guidance": [item.get("display_text", "") for item in consumed_guidance],
                "guidance_count": len(consumed_guidance),
                "guidance_details": copy.deepcopy(consumed_guidance),
                "tool_argument_retries": argument_corrections,
                "prompt": copy.deepcopy(bundle.diagnostics),
                "knowledge": {"documents": []},
                "memory": {"injected_files": list(bundle.memory_files), "weighted_files": [],
                           "extraction_mode": memory_extraction_mode(config)},
                "media_inputs": copy.deepcopy(media.audit),
                "provider_request_diagnostics": copy.deepcopy(request_diagnostics),
                "elapsed_ms": round((time.monotonic() - started) * 1000), **extra,
            }

        def close_limited(stop_reason, *, expected_todo_revision=None, **extra):
            nonlocal finished
            tool_runtime.poll_decisions(cancel=True)
            undelivered = ([entry.item for entry in interrupt_guidance]
                           + [item for _, item in delayed_guidance] + _close(channel))
            preparing_guidance.extend(item for raw in undelivered if (item := normalize_guidance(raw)) is not None)
            delayed_guidance.clear()
            interrupt_guidance.clear()
            persist_guidance(preparing_guidance)
            consumed_guidance.extend(guidance_failure_details(
                [item for _, item in pending_guidance] + preparing_guidance,
                stop_reason,
            ))
            pending_guidance.clear()
            preparing_guidance.clear()
            receipt = coordinator.finish("limited", defer_terminal=True) or {}
            live_tools = integration.live_executions()
            unfinished = [*(receipt.get("unfinished_tasks") or []), *live_tools]
            status = "partial" if receipt or live_tools else "limited"
            outcome = metadata(status, **{
                **extra, **{key: value for key, value in receipt.items() if key != "status"},
                "stop_reason": receipt.get("stop_reason") or stop_reason,
                "requested_stop_reason": stop_reason,
                "unfinished_tasks": unfinished[:80],
                "unfinished_task_count": int(receipt.get("unfinished_task_count") or 0) + len(live_tools),
                "unfinished_tasks_truncated": bool(receipt.get("unfinished_tasks_truncated"))
                    or len(unfinished) > 80,
                "retryable": False,
            })
            if cancel_event.is_set():
                raise RetryCancelled("用户停止了当前整合")
            integration.finish(status, final_payload=final_payload, metadata=outcome,
                               expected_todo_revision=expected_todo_revision)
            finished = True
            coordinator.finish("limited")
            return outcome

        iteration, dispatched, invalid_batches, argument_corrections = 0, 0, 0, 0
        time_plan_calls: dict[str, str] = {}
        ready_time_writes: set[str] = set()
        tool_batch = 0
        batch_dispatch_times: dict[str, int] = {}
        guidance_mailbox = channel if isinstance(channel, GuidanceMailbox) else None
        if resume_id:
            dispatched = len(prior)
            for execution in prior:
                if execution["status"] not in {"running", "completed", "failed", "cancelled", "handed_off"}:
                    continue
                original = json.loads(execution["original_call"])
                for action in time_plan_writes(original["name"], original["arguments"]):
                    time_plan_calls[action] = execution["tool_call_id"]
        repair_error: dict[str, Any] | None = None
        continuation = True
        plan_call_id = None
        child_notice = shell_notice = None

        def dispatch_tool_batch(calls: list[ToolCallItem], *, iteration: int, retry_recovery: bool) -> bool:
            nonlocal dispatched, tool_batch
            started_executions: dict[str, int] = {}
            batch_signatures: set[str] = set()
            continuation = False
            todo_changed = False
            batch_time_writes = {action for call in calls for action in time_plan_writes(call.name, call.arguments)}
            for call, plan_generation in task_plan_creation_batch(calls, record=tool_runtime.record):
                if cancel_event.is_set():
                    raise RetryCancelled("用户停止了当前整合")
                action = call.arguments.get("action")
                if call.name == "todo" and action in {"apply", "end"}:
                    if todo_changed or (action == "end" and len(calls) != 1):
                        tool_runtime.record(call, {
                            "ok": False, "execution": {"executed": False},
                            "error": {"code": "todo_batch_limit",
                                      "message": "每次响应最多执行一次 Todo apply；Todo end 必须单独调用"},
                        }, status="not_executed")
                        continue
                    todo_changed = True
                if call.name == "task_time" and isinstance(action, str) and (
                    action in batch_time_writes
                    or (action in time_plan_calls and action not in ready_time_writes)
                ):
                    tool_runtime.record(call, {
                        "ok": False, "execution": {"executed": False},
                        "error": {"code": "time_plan_required",
                                  "message": "未取得本轮 time_plan 的有效草案，本次未写入。"
                                             "等框架交付结果后再生成写入调用；失败或跳过时不要猜测时间。"},
                    }, status="not_executed")
                    continue
                explicitly_async = not plan_generation and _call_is_explicitly_async(call)
                continuation = (continuation or explicitly_async) and not plan_generation
                call_iterations[call.call_id] = iteration
                signature = tool_call_signature(call.name, call.arguments)
                repeat_check = (
                    call.name == "shell" and todo is not None and not retry_recovery
                    and signature in seen.entries and todo.can_repeat_check(call.arguments)
                )
                if settle_tool_without_execution(
                    call, signature=signature, integration=integration, tool_runtime=tool_runtime,
                    batch_signatures=batch_signatures, live_signatures=live_signatures,
                    failures=failures, seen=seen, identical=identical, retry_recovery=retry_recovery,
                    repeat_check=repeat_check,
                ):
                    continue
                definition = registry.get(call.name)
                context = {
                    "root": str(root), "user": user, "source": source, "session_id": session_id,
                    "run_id": run_id, "integration_id": integration_id,
                    "shell_ownership": shell.ownership(), "tool_timeout": tool_settings.get("timeout", 240),
                    "agent_timeout": (config.get("agent_runtime") or {}).get("default_timeout", DEFAULT_AGENT_TIMEOUT_SECONDS),
                    "knowledge_scopes": list(prepared.source_policy.direct_knowledge_scopes()),
                    "uploaded_files": copy.deepcopy(descriptors),
                    "task_plan_id": request.get("_task_plan_id"),
                    "task_plan_step_id": request.get("_task_plan_step_id"),
                    "task_plan_mode": request.get("_task_plan_mode"),
                }
                if call.name == "todo" and todo is not None:
                    context["todo_apply"] = todo.apply
                transform = configure_tool_call(
                    call, definition, context, request=request, integration=integration,
                    coordinator=coordinator, media=media, prompt=prompt, tool_records=tool_records,
                    run_id=run_id,
                )
                dispatched_at = next_order()
                execution_id = tool_runtime.start(call, definition, context=context,
                    timeout=float(tool_settings.get("timeout", 240)), transform=transform)
                for write in time_plan_writes(call.name, call.arguments):
                    time_plan_calls[write] = call.call_id
                    ready_time_writes.discard(write)
                started_executions[execution_id] = dispatched_at
                if explicitly_async:
                    async_execution_ids.add(execution_id)
                live_signatures[signature] = execution_id
                dispatched += 1
            tool_runtime.handoff(list(started_executions))
            if started_executions:
                tool_batch = iteration
                batch_dispatch_times.update(started_executions)
            return continuation

        def drain_tool_events(iteration: int):
            nonlocal plan_call_id
            tool_runtime.poll_decisions()
            result_events = tool_runtime.events()
            plan_boundary = None
            for event in result_events:
                if event.type == "tool_call_start":
                    yield event
                    if cancel_event.is_set():
                        raise RetryCancelled("用户停止了当前整合")
                    continue
                raw = event.result
                payload = record_tool_result(
                    event, integration=integration, iteration=call_iterations.get(event.tool_call_id, iteration),
                    async_execution_ids=async_execution_ids, live_signatures=live_signatures,
                    identical=identical, failures=failures, seen=seen, tool_records=tool_records,
                )
                if event.tool_name == "subagent_dispatch" and isinstance(raw, dict):
                    business_result = raw.get("result")
                    if isinstance(business_result, dict) and business_result.get("task_id"):
                        arguments = event.arguments
                        assert arguments is not None
                        if (business_result.get("detached") is True
                                and arguments.get("action") == "call"
                                and arguments.get("agent") == "task_plan"):
                            plan_call_id = event.tool_call_id
                        elif business_result.get("status") == "completed":
                            coordinator.acknowledge_sync(business_result["task_id"])
                yield event
                if cancel_event.is_set():
                    raise RetryCancelled("用户停止了当前整合")
                execution_id = event.metadata["execution_id"]
                if not event.metadata.get("execution_live"):
                    batch_dispatch_times.pop(execution_id, None)
                for entry in interrupt_guidance:
                    if (notice := entry.observe(event, guidance_mailbox)) is not None:
                        yield notice
                boundary = detect_task_plan_creation_boundary(
                    tool_name=event.tool_name, arguments=event.arguments or {}, result_payload=payload,
                )
                if boundary is not None:
                    plan_boundary = boundary
            return plan_boundary

        while True:
            if cancel_event.is_set():
                raise RetryCancelled("用户停止了当前整合")
            plan_boundary = yield from drain_tool_events(iteration)
            if plan_call_id and (record := coordinator.plan_result(plan_call_id)):
                plan_call_id = None
                if (record.get("stop_reason") == "plan_result_unverified"
                        and not (todo is not None and todo.engaged())):
                    outcome = close_limited("plan_result_unverified", task_id=record["id"])
                    yield RunEvent(type="done", metadata=outcome)
                    return
                plan_boundary = detect_task_plan_creation_boundary(
                    tool_name="subagent_dispatch", arguments={"action": "call", "agent": "task_plan"},
                    result_payload={"ok": record["status"] == "completed", "result": delivery(record)},
                )
            if plan_boundary is not None:
                if (source == "web" and plan_boundary.awaiting_user_approval
                        and task_plan_auto_accept_on_timeout(config)):
                    approval_timeout_plan_id = plan_boundary.plan_id
                if todo is not None and todo.engaged():
                    # Plan creation finishes the plan tool, not a Run with its own Todo.
                    outcome = None
                else:
                    outcome = close_limited(
                        plan_boundary.stop_reason, task_plan_id=plan_boundary.plan_id, plan_id=plan_boundary.plan_id,
                        awaiting_user_approval=plan_boundary.awaiting_user_approval,
                    )
                if (approval_timeout_plan_id is not None and (outcome is None or outcome["status"] == "limited")
                        and plan_boundary.revision is not None):
                    PlanStore(root, user).arm_approval_timeout(
                        approval_timeout_plan_id, plan_boundary.revision, cancel_event,
                    )
                if outcome is not None:
                    yield RunEvent(type="done", metadata=outcome)
                    return
            yield from advance_queued_guidance(
                _drain(channel), tool_batch=tool_batch, batch_dispatch_times=batch_dispatch_times,
                async_execution_ids=async_execution_ids, integration=integration, runtime=tool_runtime,
                delayed=delayed_guidance, interrupts=interrupt_guidance, mailbox=guidance_mailbox,
                ensure_owner=coordinator.ensure_started,
            )
            # Child and Shell notifications are runtime state in the virtual
            # tail, not invented user history or an extra persistence mechanism.
            live, unseen = integration.pending()
            live_tools = integration.live_executions() if live and async_execution_ids else []
            # Async executions still hold completion, but cannot unblock a required tool.
            live_tool_waiting = bool(live) and (
                not async_execution_ids or any(
                    execution["id"] not in async_execution_ids
                    for execution in live_tools
                )
            )
            # A result may commit after the event drain. Apply its boundary
            # before deciding whether the now-idle integration needs inference.
            if tool_runtime.has_events():
                continue
            pending_handoffs = {key for entry in interrupt_guidance for key in entry.targets}
            allow_notifications = not (live_tool_waiting or pending_handoffs or tool_runtime.waiting_for_decision())
            plan_waiting = plan_call_id is not None
            if interrupt_guidance and allow_notifications and not plan_waiting:
                # Result events (including the original handoff receipt) have
                # passed through the normal tool path before guidance enters VIEW.
                ready = [entry.item for entry in interrupt_guidance]
                interrupt_guidance.clear()
                append_guidance(ready)
            children, jobs = coordinator.pending(), shell.pending()
            time_plan_pending = {child["id"] for child in children
                                 if child["agent"] == "time_plan" and not plan_waiting}
            if delayed_guidance and allow_notifications and not plan_waiting:
                child_calls = {child["id"]: child.get("tool_call_id") for child in children}
                # A child submission can still be registering its required task.
                waiting_calls = [tool["tool_call_id"] for tool in live_tools
                                 if tool["name"] == "subagent_dispatch"]
                waiting_calls.extend(child_calls.values())
                waiting_calls.extend(child_calls.get(job.get("owner_task_id")) or job.get("tool_call_id")
                                     for job in jobs)
                waiting_batches = {call_iterations.get(call_id, 0) for call_id in waiting_calls}
                ready = [item for batch, item in delayed_guidance if batch not in waiting_batches]
                delayed_guidance[:] = [(batch, item) for batch, item in delayed_guidance
                                       if batch in waiting_batches]
                append_guidance(ready)
            # A dispatch receipt is not a time draft. Only explicit guidance
            # warrants another inference before the parser terminates.
            end_request = todo.end_request() if todo is not None else None
            allow_notices = allow_notifications and (not time_plan_pending or bool(pending_guidance))
            if overflow_error is None and end_request is None:
                # Reserve only when a request is permitted. Overflow recovery
                # reuses the exact notices until the Provider accepts them.
                child_notice = coordinator.notifications(heartbeat_only=plan_waiting) if allow_notices else None
                shell_notice = shell.take() if allow_notices and not plan_waiting else None
            dependencies_pending = bool(live or pending_handoffs or children or jobs or plan_waiting)
            needs_request = allow_notices and bool(
                continuation or pending_guidance or child_notice or shell_notice or unseen
                or (final_payload is None and not dependencies_pending)
            )
            if plan_waiting:
                needs_request = allow_notifications and bool(child_notice)
            if end_request is not None:
                needs_request = False
            if not needs_request:
                if dependencies_pending:
                    integration.phase("waiting")
                    pending_jobs = jobs
                    if pending_jobs:
                        yield RunEvent(type="background_job_progress", metadata={
                            "status": "waiting",
                            "jobs": [{"job_id": job["job_id"], "status": job["status"]}
                                     for job in pending_jobs],
                        })
                    if not wait_for_dependencies(
                        coordinator, cancel_event=cancel_event, channel=channel,
                        integration=integration, tool_runtime=tool_runtime, shell=shell,
                        pending_handoffs=pending_handoffs,
                        allow_notifications=allow_notifications and end_request is None,
                        plan_call_id=plan_call_id, time_plan_pending=time_plan_pending,
                    ):
                        if cancel_event.is_set():
                            raise RetryCancelled("用户停止了当前整合")
                        outcome = close_limited("completion_deadline", **(
                            {"todo_gate_reason": "completion_deadline"} if todo is not None and todo.engaged() else {}
                        ))
                        yield RunEvent(type="done", usage=usage_total, metadata=outcome)
                        return
                    continue
                todo_reason = ""
                if end_request is None:
                    revision, todo_reason, proof_seq = todo.gate() if todo is not None else (None, "", 0)
                    if todo_reason:
                        if cancel_event.is_set():
                            raise RetryCancelled("用户停止了当前整合")
                        if todo.correct(revision, todo_reason, proof_seq=proof_seq):
                            continuation = True
                            continue
                else:
                    revision, end_reason = end_request
                # Atomic mailbox closure prevents acknowledged guidance from
                # landing between the final drain and terminal commit.
                last_guidance = _drain(channel, closing=True)
                if last_guidance:
                    append_guidance(last_guidance)
                    continuation = True
                    continue
                if cancel_event.is_set():
                    raise RetryCancelled("用户停止了当前整合")
                if end_request is not None:
                    outcome = close_limited("todo_ended", expected_todo_revision=revision,
                                            todo_gate_reason="todo_ended", todo_end_reason=end_reason,
                                            text=f"Todo 提前结束：{end_reason}")
                    yield RunEvent(type="done", usage=usage_total, metadata=outcome)
                    return
                if todo_reason:
                    outcome = close_limited("no_progress_limit", expected_todo_revision=revision,
                                            todo_gate_reason="no_progress_limit",
                                            text="多次纠偏后仍无进展，已结束本轮；Todo 和已有验收证据已保留。")
                    yield RunEvent(type="done", usage=usage_total, metadata=outcome)
                    return
                coordinator.finish("completed", defer_terminal=True)
                result = metadata("completed")
                if cancel_event.is_set():
                    raise RetryCancelled("用户停止了当前整合")
                integration.finish("completed", final_payload=final_payload, metadata=result,
                                   expected_todo_revision=revision)
                finished = True
                coordinator.finish("completed")
                result = metadata("completed")
                store.update_record(source, session_id, {"run_state": "idle", "last_integration": integration_id})
                yield RunEvent(type="done", usage=usage_total, metadata=result)
                return

            if final_payload is not None:
                store.append(source, session_id, integration_id, "agent_text", final_payload, level="interim")
                final_payload = None
            iteration += 1
            native_tools = [] if plan_waiting else _native_tools(registry, failures.unavailable)
            request_tools = list(native_tools)
            tool_wire = [item.model_dump(mode="json", exclude_none=True) for item in request_tools]
            if memory_revision is not None:
                revision = memory.prompt_revision()
                if revision != memory_revision:
                    bundle = refresh_memory_prompt_bundle(bundle, root, user, config, memory_store=memory)
                    memory_revision = memory.prompt_revision()

            todo_tail = todo.tail(input_limit) if todo is not None else {}
            followup_id = (todo_tail.get("followup") or {}).get("id") if not plan_waiting else None

            def dynamic_tail():
                tail = runtime_dynamic_tail(
                    read_dynamic_tail(root, user, config, source=source, session_id=session_id),
                    integration, coordinator, dispatched=dispatched,
                    child_notice=child_notice, shell_notice=shell_notice,
                )
                if todo_tail:
                    tail["run_todo"] = todo_tail
                return tail

            request_system_prompt = (
                system_prompt_with_tool_argument_repair(
                    bundle.text,
                    tool_name=invalid_tool_name(repair_error),
                    retry_number=argument_corrections,
                    field_hint=tool_argument_repair_hint(
                        repair_error, {tool.name: tool.parameters for tool in request_tools}),
                )
                if repair_error is not None else bundle.text
            )
            media.refresh_items(virtual_media)
            if media.audit:
                yield RunEvent(type="media_input_update", metadata={"media_inputs": copy.deepcopy(media.audit)})
            if cancel_event.is_set():
                raise RetryCancelled("用户停止了当前整合")
            compression_trigger = "provider_overflow" if overflow_wire else (
                "manual" if request.get("compress") else "occupancy")
            barrier = yield from prepare_runtime_request(
                store=store, source=source, session_id=session_id, provider=provider, config=config,
                runtime=runtime, request_system_prompt=request_system_prompt, dynamic_tail=dynamic_tail,
                native_tools=native_tools, tool_wire=tool_wire, virtual_media=virtual_media,
                input_limit=input_limit, ratio=ratio, retry=retry, cancel_event=cancel_event,
                settings=settings, capabilities=reasoning.capabilities,
                force_compact=bool(overflow_wire or request.get("compress") and iteration == 1),
                skip_preventative=time.monotonic() < preventative_retry_at, run_id=run_id,
                trigger=compression_trigger, compression_started=compression_started,
                usage_total=usage_total, context_stats=context_stats, overflow_error=overflow_error,
                extract_memory=not coordinator.heartbeats_delivered,
            )
            if barrier.compaction_error is not None or barrier.compaction is not None:
                preventative_retry_at = time.monotonic() + 60
            if overflow_error is not None:
                if barrier.wire_tokens >= overflow_wire:
                    raise overflow_error
                yield RunEvent(type="retrying", metadata={"phase": "context_recovery",
                    "retry_attempt": overflow_attempts, "max_retries": 3,
                    "failed_request_id": request_diagnostics[-1]["request_id"], "committed": False})
            if compress_only:
                result = metadata("completed", compressed=barrier.compaction is not None)
                integration.continuation(False)
                integration.finish("completed", metadata=result)
                finished = True
                yield RunEvent(type="done", usage=usage_total, metadata=result)
                return
            items = barrier.snapshot.items()
            media.validate_items(items, request_system_prompt, native_tools)
            request_output_limit = model_output_token_limit(
                reasoning.capabilities, configured=max_output_tokens,
                input_tokens=max(barrier.wire_tokens, barrier.occupancy.total),
            )
            native_request = build_conversation_request(
                runtime=runtime, system_prompt=request_system_prompt, items=items, tools=request_tools,
                max_output_tokens=request_output_limit,
                stream=bool(request.get("stream", runtime.get("stream", False))),
                reasoning_enabled=reasoning.enabled, reasoning_effort=reasoning.effort,
                capabilities=reasoning.capabilities,
                user=user, source=source, session_id=session_id, run_id=run_id,
                integration_id=integration_id, snapshot_id=barrier.snapshot.snapshot_id, iteration=iteration)
            request_diagnostics.append(provider_request_diagnostic(native_request, bundle, iteration=iteration, attempt=1))
            if cancel_event.is_set():
                raise RetryCancelled("用户停止了当前整合")
            yield RunEvent(type="context_window", metadata={
                "context_snapshot": request_context_snapshot(
                    barrier, capacity=capacity, compression_ratio=ratio,
                    request_output_limit=request_output_limit),
            })
            if cancel_event.is_set():
                raise RetryCancelled("用户停止了当前整合")
            integration.request_started()
            request_inflight = True
            observed_text.clear()
            observed_reasoning.clear()
            try:
                accepted, provider_retry_recovery = yield from observed_exchange(
                    exchange(provider, native_request, config, root=root, user=user,
                             retry=retry, cancel_event=cancel_event, allow_interim=dependencies_pending),
                    store=store, source=source, session_id=session_id, integration_id=integration_id,
                    integration=integration,
                    observed_text=observed_text, observed_reasoning=observed_reasoning,
                    usage_total=usage_total, request_diagnostics=request_diagnostics,
                    native_request=native_request, bundle=bundle, iteration=iteration,
                )
            except Exception as error:
                if not is_context_length_exceeded(error) or overflow_attempts >= 3 or cancel_event.is_set():
                    raise
                integration.request_finished(continuation_required=True)
                request_inflight = False
                if getattr(error, "failed_usage", None):
                    record_provider_request(usage_total, usage_from_dict(getattr(error, "failed_usage")))
                if observed_text or observed_reasoning:
                    store.append(source, session_id, integration_id, "agent_text", {
                        "text": "".join(observed_text), "reasoning": "".join(observed_reasoning),
                        "incomplete": True, "retry_snapshot": True,
                        "request_id": getattr(error, "failed_request_id", native_request.request_id),
                    }, level="interim")
                    observed_text.clear()
                    observed_reasoning.clear()
                continuation = True
                overflow_attempts += 1
                overflow_wire = barrier.wire_tokens
                overflow_error = error
                input_limit = max(1, min(input_limit - 1, int(overflow_wire * .7)))
                context_stats["recovery_input_limit"] = input_limit
                continue
            overflow_attempts = 0
            overflow_wire = 0
            overflow_error = None
            response = accepted.response
            repair_error = None
            context_stats["provider_latency"] += accepted.latency_ms
            context_stats["latency_unit"] = "ms"
            actual_input = response.usage.input_tokens
            if (type(actual_input) is int
                    and "input_tokens" in reported_token_fields(response.usage)):
                store.observe_usage(barrier.snapshot, request_id=accepted.request.request_id,
                                    estimated=estimate_request_tokens(
                                        bundle.text, items, tool_wire), actual=actual_input)
            calls = [] if plan_waiting else [item for item in response.output if isinstance(item, ToolCallItem)]
            provider_argument_error = None if plan_waiting else response_invalid_tool_arguments_error(response)
            schemas = {tool.name: tool.parameters for tool in request_tools}
            invalid = validate_tool_call_batch(calls, schemas)
            invalid_batch = bool(
                invalid or any(call.name not in registry.tools for call in calls)
                or provider_argument_error
            )
            integration.request_finished(
                accepted_seq=barrier.snapshot.history.last_seq,
                continuation_required=bool(calls or provider_argument_error),
            )
            request_inflight = False
            coordinator.acknowledge()
            shell.acknowledge()
            if time_plan_calls.keys() - ready_time_writes:
                ready_time_writes.update(delivered_time_plan_writes(
                    time_plan_calls, coordinator.children(), barrier.snapshot.history.cards,
                    child_notice["result_ids"] if child_notice else (),
                ))
            # A valid response consumes transient media once; invalid batches
            # retain the original input for correction, with RAW unchanged.
            if not invalid_batch:
                media.acknowledge()
                virtual_media.clear()
                if followup_id is not None and todo is not None:
                    todo.acknowledge(followup_id)
            if media.audit:
                yield RunEvent(type="media_input_update", metadata={"media_inputs": copy.deepcopy(media.audit)})
            for seq, item in list(pending_guidance):
                if seq <= barrier.snapshot.history.last_seq:
                    detail = {**item.history_detail(), "ok": True, "status": "applied"}
                    consumed_guidance.append(detail)
                    pending_guidance.remove((seq, item))
                    yield RunEvent(type="guidance_applied", content=item.display_text, metadata=detail)
            record_provider_request(usage_total, usage_from_dict(
                response.usage.model_dump(mode="json", exclude_none=True)))
            interim_payload, final_payload = response_payloads(
                response, model=runtime["model"],
                allow_final=not dependencies_pending,
            )
            for payload in (interim_payload, final_payload):
                if payload is not None:
                    all_text.append(payload["text"])
                    all_reasoning.append(payload["reasoning"])
            if interim_payload is not None:
                store.append(source, session_id, integration_id, "agent_text", interim_payload, level="interim")
            if interim_payload is not None or final_payload is not None:
                # The typed response now owns these deltas: the interim card is
                # durable and the final candidate is buffered separately.
                observed_text.clear()
                observed_reasoning.clear()
            if invalid_batch:
                # Record what the model requested and why no tool ran. Correction
                # is a new inference over these facts; no integration/tool replay.
                for call in calls:
                    tool_runtime.record(call, {
                        "ok": False, "execution": {"executed": False},
                        "error": {"code": "invalid_tool_batch",
                                  "message": "整批未执行。请按当前工具 Schema 修正参数后重新提出调用。"},
                    }, status="invalid_arguments")
                invalid_batches += 1
                if invalid_batches > argument_repairs:
                    detail = provider_argument_error or invalid or {}
                    hint = tool_argument_repair_hint(detail, schemas)
                    raise ProviderResponseError({
                        **detail, "code": "invalid_tool_arguments", "retryable": False,
                        "message": "Provider 工具参数纠错次数耗尽；整批未执行，未重放任何副作用。" + hint,
                    }, failed_request_id=accepted.request.request_id)
                argument_corrections += 1
                if provider_argument_error is not None and not calls:
                    repair_error = provider_argument_error
                continuation = True
                observed_text.clear()
                observed_reasoning.clear()
                continue
            invalid_batches = 0
            continuation = dispatch_tool_batch(calls, iteration=iteration, retry_recovery=provider_retry_recovery)
            observed_text.clear()
            observed_reasoning.clear()
    except BaseException as error:
        if compression_started:
            yield RunEvent(type="context_compression", content="压缩未完成，原有上下文保持不变", metadata={
                "status": "failed", "trigger": str(compression_started.get("trigger") or "occupancy"),
                "run_id": run_id,
                "history_tokens_before": int(compression_started.get("history_tokens_before") or 0),
                "absorbed_cards": int(compression_started.get("absorbed_cards") or 0),
            })
            compression_started.clear()
        if error is not overflow_error and getattr(error, "failed_usage", None):
            record_provider_request(usage_total, usage_from_dict(getattr(error, "failed_usage")))
        account_compression_failure(error, usage_total, context_stats)
        cleanup_attempted = True
        cleanup_errors = []
        def cleanup(operation):
            try:
                return operation()
            except Exception as cleanup_error:
                # Retain the primary error and durable execution fence. Never
                # pretend a failed cleanup committed, nor rerun it in finally.
                cleanup_errors.append({"exception_type": type(cleanup_error).__name__})
                return None
        if integration is not None and not finished:
            if tool_runtime is not None:
                cleanup(lambda: tool_runtime.poll_decisions(cancel=True))
            if request_inflight:
                cleanup(lambda: integration.request_finished())
            final_guidance = (preparing_guidance + [entry.item for entry in interrupt_guidance]
                              + [item for _, item in delayed_guidance]
                              + (cleanup(lambda: _close(channel)) or []))
            if "persist_guidance" in locals():
                final_guidance = cleanup(lambda: persist_guidance(final_guidance)) or final_guidance
            consumed_guidance.extend(guidance_failure_details(
                [item for _, item in pending_guidance] + final_guidance,
            "run_cancelled" if cancel_event.is_set() else "run_failed"))
            pending_guidance.clear()
            interrupt_guidance.clear()
            delayed_guidance.clear()
            preparing_guidance.clear()
            cancelled = (isinstance(error, (RetryCancelled, GeneratorExit))
                         or cancel_event.is_set() or getattr(error, "cancelled", False) is True)
            if cancelled:
                cancel_event.set()
            stop_deadline = time.monotonic() + STOP_CLEANUP_SECONDS
            terminal_status = "cancelled" if cancelled else "failed"
            receipt = (cleanup(lambda: coordinator.finish(terminal_status, defer_terminal=True))
                       if coordinator is not None else None) or {}
            if cancelled and tool_runtime is not None:
                stop_events = cleanup(lambda: tool_runtime.drain_stop(deadline=stop_deadline)) or []
                if isinstance(error, Exception) and not isinstance(error, HOST_CONTROL_EXCEPTIONS):
                    yield from stop_events
            live_tools = (cleanup(integration.live_executions) or [])
            partial_status = bool(receipt or live_tools)
            partial = final_payload or {"text": "".join(observed_text), "reasoning": "".join(observed_reasoning),
                                        "incomplete": True}
            failure_metadata = build_failure_metadata(
                error, usage=usage_total, context=context_stats,
                guidance=consumed_guidance, argument_corrections=locals().get("argument_corrections", 0),
                media_inputs=media.audit if media is not None else [],
                request_diagnostics=request_diagnostics, receipt=receipt, live_tools=live_tools,
                cancelled=cancelled,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
            if todo is not None and not cancelled and (
                getattr(error, "retry_budget_exhausted", False)
                or getattr(error, "code", "") == "invalid_tool_arguments"
            ):
                failure_metadata["todo_gate_reason"] = "run_retry_exhausted"
            cleanup(lambda: integration.finish(
                failure_metadata["status"],
                final_payload=partial if partial.get("text") or partial.get("reasoning") else None,
                metadata=failure_metadata))
            if not cleanup_errors and coordinator is not None:
                cleanup(lambda: coordinator.finish(terminal_status))
            finished = not cleanup_errors
            if isinstance(error, HOST_CONTROL_EXCEPTIONS) or not isinstance(error, Exception):
                raise
            if (cancelled or partial_status) and finished:
                outcome = (cleanup(lambda: metadata(
                    failure_metadata["status"], **{
                        key: value for key, value in failure_metadata.items()
                        if key not in {"status", "usage", "context", "guidance_details", "media_inputs"}
                    },
                )) if "metadata" in locals() else {
                    **failure_metadata, "integration_id": integration_id,
                })
                if outcome is not None:
                    yield RunEvent(type="done", metadata=outcome)
                    return
        if isinstance(error, HOST_CONTROL_EXCEPTIONS) or not isinstance(error, Exception):
            raise
        event = error_event(error, phase="cardstream")
        event.metadata.update(committed=integration is not None, retryable=False,
                              status="failed", cancelled=cancel_event.is_set(),
                              integration_id=integration_id, context=context_stats,
                              media_inputs=copy.deepcopy(media.audit) if media is not None else [],
                              guidance_details=consumed_guidance, cleanup_errors=cleanup_errors,
                              terminal_committed=finished)
        if event.error is not None and event.metadata.get("retryable") is False:
            event.error["retryable"] = False
        yield event
    finally:
        if not finished and not cleanup_attempted and integration is not None:
            # Generator close is not permission to orphan live execution truth.
            cancel_event.set()
            try:
                if tool_runtime is not None:
                    tool_runtime.poll_decisions(cancel=True)
                stop_deadline = time.monotonic() + STOP_CLEANUP_SECONDS
                if request_inflight:
                    integration.request_finished()
                receipt = coordinator.finish("cancelled", defer_terminal=True) if coordinator is not None else None
                if tool_runtime is not None:
                    tool_runtime.drain_stop(deadline=stop_deadline)
                live_tools = integration.live_executions()
                integration.finish("partial" if receipt or live_tools else "cancelled", final_payload=final_payload, metadata={
                    **(receipt or {}),
                    "status": "partial" if receipt or live_tools else "cancelled",
                    "unfinished_tools": live_tools,
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                })
                if coordinator is not None:
                    coordinator.finish("cancelled")
            except Exception:
                logging.getLogger(__name__).exception("CardStream generator cleanup failed")
        try:
            _close(channel)
        except Exception:
            logging.getLogger(__name__).exception("CardStream guidance mailbox cleanup failed")
