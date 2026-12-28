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
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from events import RunEvent
from provider.adapters.context_fidelity import FEATURE, invalid as invalid_native_replay
from provider.protocol.enums import ResponseStatus
from provider.protocol.models import (
    MessageItem, ToolCallItem,
)
from provider.protocol.errors import CapabilityError
from provider.retry import RetryCancelled
from provider.tool_arguments import is_subagent_status
from provider.token_usage import reported_token_fields
from run.agents import TaskCoordinator, delivery
from run.cards import CardCapacityError, CardConflictError, IntegrationStore, estimate_request_tokens, load_native_checkpoint
from run.config import (
    DEFAULT_AGENT_TIMEOUT_SECONDS,
    DEFAULT_COMPRESSION_TIMEOUT_SECONDS,
    build_prompt_bundle,
    memory_prompt_injection,
    read_dynamic_tail,
    refresh_memory_prompt_bundle,
    task_plan_auto_accept_on_timeout,
)
from run.context import auto_threshold_bounds, decision_observation, decide_threshold, task_state
from run.extensions import MediaInputHost, model_output_token_limit
from run.infra import EngineError, new_usage_total, record_provider_request, usage_from_dict
from run.memory import (
    MEMORY_WRITE_ACTIONS, MEMORY_WRITE_TOOLS, MemoryStore, memory_extraction_mode, memory_snapshots,
)
from run.tasks import (
    PlanStore, delivered_time_plan_writes, detect_task_plan_creation_boundary,
    task_plan_creation_batch, time_plan_writes,
)
from run.conversation.native_fidelity import NativeFidelity
from run.tools import (
    ConsecutiveIdenticalToolCallTracker,
    ConsecutiveToolFailureTracker,
    STOP_CLEANUP_SECONDS,
    ShellInbox,
    ToolRuntime,
    partition_tool_call_batch,
    response_invalid_tool_arguments_error,
    system_prompt_with_tool_argument_repair,
    tool_argument_repair_hint,
    tool_call_signature,
)
from run.conversation.batch_policy import batch_admission, batch_can_admit_independently
from run.conversation.guidance import GuidanceInput, GuidanceMailbox, QueuedGuidance, next_order, normalize_guidance
from run.conversation.guidance_runtime import (
    InterruptGuidance, advance_queued_guidance, guidance_failure_details, prepare_guidance,
)
from run.conversation.provider_exchange import AcceptedResponse, ProviderResponseError, StaleMemorySnapshot, exchange
from run.conversation.provider_events import is_context_length_exceeded
from run.conversation.request_input import content_display
from run.conversation.request_diagnostics import append_request_diagnostic, build_conversation_request
from run.conversation.session_setup import prepare_session_runtime, restore_context_policy
from run.conversation.todo import TodoRequest
from run.conversation.runtime_helpers import (
    close_mailbox as _close,
    native_tools as _native_tools,
    positive as _positive,
    response_payloads,
    compression_failure_event,
    finalize_failure,
    restore_execution_facts,
    call_is_explicitly_async as _call_is_explicitly_async,
    observed_exchange,
    account_compression_failure,
    prepare_runtime_request,
    request_context_snapshot,
    configure_tool_call,
    record_tool_result,
    settle_tool_without_execution,
    runtime_dynamic_tail,
    wait_for_dependencies,
)

def _apply_automatic_context_policy(
    barrier, *, context_policy, input_limit, provider, config, runtime, capabilities,
    capacity, cancel_event, decision_deadline, usage_total, context_stats,
    dynamic_tail, store, source, session_id, channel, tool_runtime,
):
    """Publish fresh decisions and recheck points, never transient fallback or stale results."""
    if context_policy.mode == "auto":
        used = max(barrier.occupancy.total, barrier.wire_tokens)
        bounds = auto_threshold_bounds(input_limit, used)
        frozen = barrier.snapshot.history
        last_seq = frozen.last_seq
        previous = context_policy.threshold, context_policy.recheck
        changed = False
        if barrier.compaction is not None:
            if bounds is None:
                context_policy.defer_auto(
                    input_limit, used, last_seq, reason="压后占用没有留出软阈值增长空间",
                )
                changed = True
            else:
                observation = decision_observation(barrier, bounds, policy=context_policy, capacity=capacity)
                decision_started = time.monotonic()
                proposed, status, reason = decide_threshold(
                    observation, provider=provider, config=config, model=runtime["model"],
                    capabilities=capabilities, capacity=capacity, cancel_event=cancel_event,
                    remaining_seconds=decision_deadline - decision_started, usage_total=usage_total,
                )
                context_stats["window_decision_latency_ms"] = (
                    context_stats.get("window_decision_latency_ms", 0)
                    + round(1000 * (time.monotonic() - decision_started))
                )
                if cancel_event.is_set():
                    raise RetryCancelled("用户停止了当前整合")
                latest_task = task_state(dynamic_tail())
                current = store.session(source, session_id)
                if (current is None or current["lifecycle"] != "open"
                        or (current["generation"], current["view_epoch"], current["last_seq"])
                           != (frozen.generation, frozen.view_epoch, frozen.last_seq)
                        or (channel is not None and channel.qsize()) or tool_runtime.has_events()
                        or latest_task != observation["task"]):
                    context_policy.decision_status = "stale"
                    context_policy.decision_reason = "决策期间任务或上下文发生变化，保留原阈值"
                else:
                    context_policy.apply_auto(bounds, proposed=proposed, status=status, reason=reason)
                    changed = proposed is not None
        elif context_policy.threshold is None:
            changed = bounds is not None or barrier.auto_rechecked or context_policy.recheck is None
            if bounds is not None:
                context_policy.apply_auto(bounds, status="rearmed", reason="请求重新腾出了软阈值增长空间")
            elif changed:
                context_policy.defer_auto(
                    input_limit, used, last_seq, reason="当前占用没有留出软阈值增长空间",
                )
        if changed and not cancel_event.is_set():
            state = context_policy.session_record(runtime, capabilities, input_limit, frozen.generation)
            if not store.save_auto_context(frozen, state):
                context_policy.threshold, context_policy.recheck = previous
                context_policy.decision_status = "stale"
                context_policy.decision_reason = "会话已变化，未保存本次阈值"
        barrier = replace(barrier, compression_threshold=context_policy.threshold)
    return barrier


def _init_native_fidelity(integration, runtime, *, enabled, resume_id, compress_only):
    if runtime.get(FEATURE) is not True:
        if resume_id and load_native_checkpoint(integration) is not None:
            raise invalid_native_replay("native_replay_opt_out_requires_new_run")
        return None
    if not enabled or compress_only:
        raise invalid_native_replay("native_replay_unavailable")
    return NativeFidelity.restore(integration) if resume_id else NativeFidelity(integration.id)


def _acknowledge_model_response(integration, fidelity, response, snapshot, continuation_required):
    if fidelity is not None:
        fidelity.accept_and_checkpoint(
            integration, response, snapshot=snapshot, continuation_required=continuation_required,
        )
    else:
        integration.request_finished(accepted_seq=snapshot.history.last_seq, continuation_required=continuation_required)


def _cancel_open_run(integration, tool_runtime, coordinator, cancel_event, *, request_inflight, final_payload, started):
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


def run_conversation(request, *, root: Path, provider_factory, tool_registry_factory,
                     cancel_event: threading.Event):
    run = _Conversation(request, root, cancel_event)
    try:
        run.prepare(provider_factory, tool_registry_factory)
        with run.store.wal_session():
            while not run.finished:
                turn = yield from run.next_turn()
                if turn is not None:
                    yield from run.exchange(turn)
    except BaseException as error:
        yield from run.fail(error)
    finally:
        run.close()


@dataclass(frozen=True, slots=True)
class _Turn:
    plan_waiting: bool
    dependencies_pending: bool
    children_pending: bool = False


class _Conversation:
    """State owned by one integration, never shared across runs or sessions."""

    def __init__(self, request, root: Path, cancel_event: threading.Event):
        self.request = request
        self.root = root
        self.cancel_event = cancel_event
        self.initialized = False
        self.argument_corrections = 0
        self.user, self.source, self.session_id = (self.request[key].strip() for key in ("user", "source", "session_id"))
        self.run_id = str(self.request.get("run_id") or "run_" + uuid4().hex)
        self.resume_id = str(self.request.get("_resume_decision_integration") or "")
        self.integration_id = (self.resume_id or self.request.get("_reference_integration_id")
                               or self.request.get("_plan_integration_id") or "integration_" + uuid4().hex)
        self.channel = self.request.get("_guidance_queue")
        self.integration: IntegrationStore
        self.tool_runtime: ToolRuntime
        self.todo = None
        self.approval_timeout_plan_id = None
        self.finished = False
        self.cleanup_attempted = False
        self.request_inflight = False
        self.compression_started: dict[str, int | str] = {}
        self.consumed_guidance: list[dict] = []
        self.pending_guidance: list[tuple[int, GuidanceInput]] = []
        self.delayed_guidance: list[tuple[int, GuidanceInput]] = []
        self.interrupt_guidance: list[InterruptGuidance] = []
        self.preparing_guidance: list[GuidanceInput] = []
        self.guidance_seqs: dict[str, int] = {}
        self.usage_total = new_usage_total()
        self.all_text, self.all_reasoning, self.tool_records = [], [], []
        self.last_acknowledged_seq = 0
        self.observed_text, self.observed_reasoning = [], []
        self.request_diagnostics = []
        self.context_stats: dict[str, Any] = {
            "engine": "cardstream", "storage": "cards.sqlite3", "provider_latency": 0,
            "compression_latency": 0, "compression_input_tokens": 0, "compression_output_tokens": 0,
        }
        self.final_payload = None
        self.overflow_attempts = self.overflow_wire = 0
        self.overflow_error = None
        self.preventative_retry_at = 0.0
        self.started = time.monotonic()
        self.runtime_state: dict[str, object] = {}

    def prepare(self, provider_factory, tool_registry_factory) -> None:
        session = prepare_session_runtime(
            self.request, root=self.root, user=self.user, source=self.source, session_id=self.session_id,
            integration_id=self.integration_id, resume_id=self.resume_id, run_id=self.run_id,
            bind_owned_stop=self.request.get("_bind_owned_stop"), provider_factory=provider_factory,
            tool_registry_factory=tool_registry_factory, cancel_event=self.cancel_event, usage_total=self.usage_total,
            runtime_state=self.runtime_state,
        )
        self.run_id = session.run_id
        self.compress_only, content_blocks = session.compress_only, session.content_blocks
        self.config, self.runtime, self.provider = session.config, session.runtime, session.provider
        self.store = session.store
        self.integration, self.tool_runtime = session.integration, session.tool_runtime
        resumed_record, self.settings, self.tool_settings = session.resumed_record, session.settings, session.tool_settings
        self.argument_repairs = session.argument_repairs
        self.reasoning, self.max_output_tokens = session.reasoning, session.max_output_tokens
        self.native_capacity = ""
        transition = (resumed_record or {}).get("native_transition")
        self.fidelity = None if transition and transition.get("mode") in {"summary", "ordinary"} else _init_native_fidelity(
            self.integration, self.runtime, enabled=self.reasoning.enabled, resume_id=self.resume_id, compress_only=self.compress_only,
        )
        from run.extensions import reasoning_scope, replay_extensions
        caps = self.reasoning.capabilities
        self.replay_scope = (reasoning_scope(self.runtime, caps, self.integration_id)
                             if self.reasoning.enabled and caps and (
                                 caps.extensions.get("tool_reasoning_replay") == "reasoning_content"
                                 or replay_extensions(caps))
                             else "")
        self.capacity, self.input_limit = session.capacity, session.input_limit
        self.context_policy, self.context_model = restore_context_policy(
            self.settings, self.runtime, self.reasoning.capabilities, self.input_limit, resumed_record, session.session_state,
        )
        self.ratio, self.retry, self.todo, self.registry = session.ratio, session.retry, session.todo, session.registry
        self.prepared = session.prepared
        self.package_tools = {
            self.root / component["target"]: component
            for snapshot in self.request.get("_package_reference_snapshots", ())
            for component in snapshot["components"] if component["kind"] == "tool"
        }
        self.context_stats.update(self.capacity)
        if resumed_record and resumed_record.get("todo_board") and self.todo is None:
            raise EngineError("恢复的 Run 有未结算的 Todo，但当前配置不允许使用 Todo")
        self.failures = ConsecutiveToolFailureTracker(
            _positive(self.config.get("history") or {}, "consecutive_tool_fail_limit", 5))
        self.identical = ConsecutiveIdenticalToolCallTracker(
            _positive(self.tool_settings, "consecutive_identical_call_limit", 3))
        self.call_iterations: dict[str, int] = {}
        self.seen, self.live_signatures, self.async_execution_ids, prior = restore_execution_facts(
            self.store, self.integration, self.resume_id, self.identical)
        self.memory = MemoryStore(self.root, self.user, self.config)
        inject_memory = (memory_prompt_injection(self.config, kind="important")
                         or memory_prompt_injection(self.config, kind="tiered"))
        initial_revision = self.memory.prompt_revision() if inject_memory else None
        self.bundle = build_prompt_bundle(
            self.root, self.user, self.config, tool_registry=self.registry,
            memory_store=self.memory, source=self.source, session_id=self.session_id,
        )
        self.memory_revision = initial_revision
        self.memory_replans = 0
        self.request["_cardstream_integration_id"] = self.integration_id
        self.request["_cardstream_generation"] = self.integration.generation
        self.request["_cardstream_meter_key"] = self.store.meter.key
        self.coordinator = TaskCoordinator(self.root, self.user, self.source, self.session_id, self.run_id, self.request)
        bind_owned_stop = self.request.get("_bind_owned_stop")
        if callable(bind_owned_stop):
            def stop_owned():
                try:
                    try:
                        self.tool_runtime.cancel_decisions()
                    finally:
                        self.coordinator.request_stop()
                finally:
                    if self.approval_timeout_plan_id is not None:
                        PlanStore(self.root, self.user).disarm_approval_timeout(self.approval_timeout_plan_id)
            bind_owned_stop(stop_owned)
        self.shell = ShellInbox(self.root, self.user, self.source, self.session_id, root_task_id=self.coordinator.id)
        self.descriptors = self.prepared.uploaded_descriptors
        self.prompt = content_display(content_blocks)
        self.media = MediaInputHost(
            root=self.root, user=self.user, scope=("main", self.source, self.session_id, self.run_id), state={},
            config=self.config, runtime_provider=self.runtime, provider=self.provider, session_id=self.session_id,
            known=self.descriptors, user_text=self.prompt, cancel_event=self.cancel_event,
            input_limit=self.input_limit, visible_asset_ids=self.prepared.direct_asset_ids,
            # An executor-managed step can inherit the original chat's source.
            allow_unlisted_paths=(
                self.source in {"web", "cli"} and self.request.get("_task_plan_mode") != "executor_managed"
            ),
        )
        self.virtual_media = []
        self.direct_input = None
        if self.prepared.provider_media:
            self.virtual_media.append(MessageItem.text("user",
                "[本次模型请求已携带用户输入的原生媒体，请现在直接读取；"
                "无需等待最终回复或下一条用户消息。对应 RAW 中的资产引用。]"))
            self.virtual_media[-1] = self.virtual_media[-1].model_copy(update={
                "content": [*self.virtual_media[-1].content, *self.prepared.provider_media],
            })
        if not self.compress_only and not self.resume_id:
            initial = self.store.append(self.source, self.session_id, self.integration_id, "user_text", {
                "text": self.prompt, "content": [block.model_dump(mode="json", exclude_none=True)
                                              for block in self.prepared.durable_user_content_blocks],
                "attachments": self.prepared.history_attachments,
                "metadata": {**copy.deepcopy(self.request.get("_user_metadata") or {}),
                             **({"managed_step": True} if self.request.get("_task_plan_mode") == "executor_managed" else {}),
                             **({"task_plan_id": self.request["_task_plan_id"]} if self.request.get("_task_plan_id") else {})},
            }, level="initial", event_key=f"{self.integration_id}:initial",
                expected_generation=self.integration.generation)
            if self.fidelity is not None and self.prepared.provider_media:
                self.direct_input = initial
        self.initialized = True
        self.iteration = self.dispatched = self.invalid_batches = 0
        self.status_wait = False
        self.time_plan_calls: dict[str, str] = {}
        self.ready_time_writes: set[str] = set()
        self.tool_batch = 0
        self.batch_dispatch_times: dict[str, int] = {}
        self.guidance_mailbox = self.channel if isinstance(self.channel, GuidanceMailbox) else None
        self.guidance_source = self.guidance_mailbox or QueuedGuidance(self.channel)
        if self.resume_id:
            self.dispatched = len(prior)
            for execution in prior:
                if execution["status"] not in {"running", "completed", "failed", "cancelled", "handed_off"}:
                    continue
                original = json.loads(execution["original_call"])
                for action in time_plan_writes(original["name"], original["arguments"]):
                    self.time_plan_calls[action] = execution["tool_call_id"]
        self.repair_error: dict[str, object] | None = None
        self.continuation = True
        self.plan_call_id = None
        self.child_notice = self.shell_notice = None

    def persist_guidance(self, values, *, steer=False):
        normalized = [item for raw in values if (item := normalize_guidance(raw)) is not None]
        if not normalized:
            return normalized
        seqs = {}
        with self.store.db(write=True) as db:
            for item in normalized:
                item.id = item.id or "guidance_" + uuid4().hex
                if item.id in self.guidance_seqs or item.id in seqs:
                    continue
                safe_detail = guidance_failure_details([item], "received")[0]
                card = self.store.append(self.source, self.session_id, self.integration_id, "user_text", {
                    "text": item.text or item.display_text,
                    "attachments": safe_detail["uploaded_files"], "guidance_id": item.id,
                }, level="guidance", event_key=f"{self.integration_id}:guidance:{item.id}",
                    expected_generation=self.integration.generation, transaction=db)
                seqs[item.id] = card.seq
            if steer and self.todo is not None and seqs:
                self.todo.steer(max(seqs.values()), transaction=db)
        self.guidance_seqs.update(seqs)
        return normalized

    def append_guidance(self, values):
        if not values:
            return
        # Keep dequeued inputs owned even if a RAW write fails.
        normalized = [item for raw in values if (item := normalize_guidance(raw)) is not None]
        self.preparing_guidance.extend(normalized)
        if self.final_payload is not None:
            self.store.append(self.source, self.session_id, self.integration_id, "agent_text", self.final_payload, level="interim")
            self.final_payload = None
        self.persist_guidance(normalized, steer=True)
        prepared_guidance = prepare_guidance(
            normalized, root=self.root, user=self.user, source=self.source, session_id=self.session_id, config=self.config,
            runtime_provider=self.runtime, provider=self.provider, cancel_event=self.cancel_event,
            known_descriptors=self.descriptors,
        )
        self.descriptors.extend(prepared_guidance.uploaded_descriptors)
        self.media.visible_asset_ids.update(prepared_guidance.direct_asset_ids)
        for original, item, message in zip(
            normalized, prepared_guidance.inputs, prepared_guidance.messages, strict=True,
        ):
            self.pending_guidance.append((self.guidance_seqs[item.id], item))
            self.preparing_guidance.remove(original)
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
                    self.virtual_media.append(MessageItem.model_validate({
                        "id": "msg_guidance_media_" + uuid4().hex,
                        "role": "user", "content": [{
                            "type": "text", "text":
                            "[本次模型请求已携带运行中新增的原生媒体，请现在直接读取；"
                            f"无需等待最终回复或下一条用户消息。guidance_id={item.id}]",
                        }, *media_blocks],
                    }))

    def metadata(self, status, **extra):
        from run.cards import usage as accounting
        with self.store.inspect() as db:
            totals = accounting.turn_totals(db, self.integration.key, [self.integration_id]) if db else {}
        usage = accounting.inclusive(copy.deepcopy(self.usage_total), totals.get(self.integration_id), live=True)
        return {
            "user": self.user, "source": self.source, "session_id": self.session_id, "run_id": self.run_id,
            "integration_id": self.integration_id, "root_execution_id": self.integration.root_execution_id,
            "status": status,
            "committed": True, "cancelled": status == "cancelled",
            "text": self.final_payload["text"] if status == "completed" and self.final_payload else "".join(self.all_text),
            "reasoning": "".join(self.all_reasoning),
            "final_item_ids": [item["id"] for item in (self.final_payload or {}).get("provider_output", [])
                               if item["type"] == "message"] if status == "completed" else [],
            "tool_calls": self.dispatched, "usage": usage,
            "context": {**self.context_stats, **self.capacity,
                        **self.store.context_metrics(self.source, self.session_id)},
            "guidance": [item.get("display_text", "") for item in self.consumed_guidance],
            "guidance_count": len(self.consumed_guidance),
            "guidance_details": copy.deepcopy(self.consumed_guidance),
            "tool_argument_retries": self.argument_corrections,
            "prompt": copy.deepcopy(self.bundle.diagnostics),
            "knowledge": {"documents": []},
            "memory": {"injected_files": list(self.bundle.memory_files), "weighted_files": [],
                       "extraction_mode": memory_extraction_mode(self.config)},
            "media_inputs": copy.deepcopy(self.media.audit),
            "provider_request_diagnostics": copy.deepcopy(self.request_diagnostics),
            "elapsed_ms": round((time.monotonic() - self.started) * 1000), **extra,
        }

    def close_limited(self, stop_reason, *, expected_todo_revision=None, **extra):
        self.tool_runtime.poll_decisions(cancel=True)
        undelivered = ([entry.item for entry in self.interrupt_guidance]
                       + [item for _, item in self.delayed_guidance] + _close(self.channel))
        self.preparing_guidance.extend(item for raw in undelivered if (item := normalize_guidance(raw)) is not None)
        self.delayed_guidance.clear()
        self.interrupt_guidance.clear()
        self.persist_guidance(self.preparing_guidance)
        self.consumed_guidance.extend(guidance_failure_details(
            [item for _, item in self.pending_guidance] + self.preparing_guidance,
            stop_reason,
        ))
        self.pending_guidance.clear()
        self.preparing_guidance.clear()
        receipt = self.coordinator.finish("limited", defer_terminal=True) or {}
        live_tools = self.integration.live_executions()
        unfinished = [*(receipt.get("unfinished_tasks") or []), *live_tools]
        status = "partial" if receipt or live_tools else "limited"
        outcome = self.metadata(status, **{
            **extra, **{key: value for key, value in receipt.items() if key != "status"},
            "stop_reason": receipt.get("stop_reason") or stop_reason,
            "requested_stop_reason": stop_reason,
            "unfinished_tasks": unfinished[:80],
            "unfinished_task_count": int(receipt.get("unfinished_task_count") or 0) + len(live_tools),
            "unfinished_tasks_truncated": bool(receipt.get("unfinished_tasks_truncated"))
                or len(unfinished) > 80,
            "retryable": False,
        })
        if self.cancel_event.is_set():
            raise RetryCancelled("用户停止了当前整合")
        self.integration.finish(status, final_payload=self.final_payload, metadata=outcome,
                           expected_todo_revision=expected_todo_revision)
        self.finished = True
        self.coordinator.finish("limited")
        return outcome

    def dispatch_tool_batch(self, calls: list[ToolCallItem], *, iteration: int, retry_recovery: bool,
                            todo_request: TodoRequest | None,
                            invalid_receipts: dict[str, dict[str, Any]] | None = None) -> bool:
        started_executions: dict[str, int] = {}
        batch_signatures: set[str] = set()
        continuation = False
        todo_changed = False
        batch_time_writes = {action for call in calls for action in time_plan_writes(call.name, call.arguments)}
        for call, plan_generation in task_plan_creation_batch(calls, record=self.tool_runtime.record):
            if self.cancel_event.is_set():
                raise RetryCancelled("用户停止了当前整合")
            if invalid_receipts and call.call_id in invalid_receipts:
                self.tool_runtime.record(call, invalid_receipts[call.call_id], status="invalid_arguments")
                continue
            definition = self.registry.get(call.name)
            todo_changed, rejection = batch_admission(
                call.name, call.arguments.get("action"), batch_size=len(calls),
                todo_changed=todo_changed, batch_time_writes=batch_time_writes,
                time_plan_calls=self.time_plan_calls, ready_time_writes=self.ready_time_writes,
                definition=definition,
            )
            if rejection is not None:
                self.tool_runtime.record(call, {
                    "ok": False, "execution": {"executed": False}, "error": rejection,
                }, status="not_executed")
                continue
            explicitly_async = not plan_generation and _call_is_explicitly_async(call)
            continuation = (continuation or explicitly_async) and not plan_generation
            self.call_iterations[call.call_id] = iteration
            signature = tool_call_signature(call.name, call.arguments)
            repeat_check = (
                (call.name in {"shell", "exec"} or definition.plugin == "shell")
                and self.todo is not None and not retry_recovery
                and signature in self.seen.entries and self.todo.can_repeat_check(call.arguments)
            )
            if call.name == "todo" and todo_request is not None and not retry_recovery:
                repeat_check = todo_request.permits_repeat(
                    call.arguments.get("action"), self.seen.entries.get(signature, {}),
                )
            if settle_tool_without_execution(
                call, signature=signature, integration=self.integration, tool_runtime=self.tool_runtime,
                batch_signatures=batch_signatures, live_signatures=self.live_signatures,
                failures=self.failures, seen=self.seen, identical=self.identical, retry_recovery=retry_recovery,
                repeat_check=repeat_check, definition=definition,
            ):
                continue
            if (component := self.package_tools.get(definition.directory)) is not None:
                from store.runtime.references import tool_still_allowed
                if not tool_still_allowed(self.root, self.user, definition, component):
                    self.tool_runtime.record(call, {
                        "ok": False, "execution": {"executed": False},
                        "error": {"code": "capability_tool_unavailable",
                                  "message": "能力包工具已停用、权限已撤销或受管文件异常，本次未执行。"},
                    }, status="not_executed")
                    continue
            context = {
                "root": str(self.root), "user": self.user, "source": self.source, "session_id": self.session_id,
                "run_id": self.run_id, "integration_id": self.integration_id,
                "root_execution_id": self.integration.root_execution_id,
                "shell_ownership": self.shell.ownership(), "tool_timeout": self.tool_settings.get("timeout", 240),
                "agent_timeout": (self.config.get("agent_runtime") or {}).get("default_timeout", DEFAULT_AGENT_TIMEOUT_SECONDS),
                "knowledge_scopes": list(self.prepared.source_policy.direct_knowledge_scopes()),
                "uploaded_files": copy.deepcopy(self.descriptors),
                "task_plan_id": self.request.get("_task_plan_id"),
                "task_plan_step_id": self.request.get("_task_plan_step_id"),
                "task_plan_mode": self.request.get("_task_plan_mode"),
            }
            if (
                call.name in MEMORY_WRITE_TOOLS
                or (
                    call.name == "memory_manage"
                    and call.arguments.get("action") in MEMORY_WRITE_ACTIONS
                )
            ):
                # 用户意图由主智能体理解。宿主只核对调用来源、引导水位和读取版本，不传用户原文。
                with self.guidance_source.guard_delivery(len(self.consumed_guidance)) as current:
                    context["memory_intent_current"] = (
                        current and not self.source.startswith("background:")
                        and self.request.get("_task_plan_mode") != "executor_managed"
                    )
                context["memory_snapshots"] = memory_snapshots(self.tool_records, call.arguments)
            if call.name == "multimodal" or definition.plugin == "multimodal":
                context["usage_scope"] = self.integration.usage_scope.for_tool(call.name, call.call_id)
            if call.name == "todo" and todo_request is not None:
                context["todo_apply"] = todo_request
            transform = configure_tool_call(
                call, definition, context, request=self.request, integration=self.integration,
                coordinator=self.coordinator, media=self.media, prompt=self.prompt, tool_records=self.tool_records,
                run_id=self.run_id,
            )
            dispatched_at = next_order()
            execution_id = self.tool_runtime.start(call, definition, context=context,
                timeout=float(self.tool_settings.get("timeout", 240)), transform=transform)
            for write in time_plan_writes(call.name, call.arguments):
                self.time_plan_calls[write] = call.call_id
                self.ready_time_writes.discard(write)
            started_executions[execution_id] = dispatched_at
            if explicitly_async:
                self.async_execution_ids.add(execution_id)
            self.live_signatures[signature] = execution_id
            self.dispatched += 1
        self.tool_runtime.handoff(list(started_executions))
        if started_executions:
            self.tool_batch = iteration
            self.batch_dispatch_times.update(started_executions)
        return continuation

    def drain_tool_events(self, iteration: int):
        self.tool_runtime.poll_decisions()
        plan_boundary = None
        for event in self.tool_runtime.events():
            # Cancellation stops orchestration, not delivery of drained receipts.
            if self.cancel_event.is_set() or event.type == "tool_call_start":
                yield event
                continue
            raw = event.result
            payload = record_tool_result(
                event, integration=self.integration, iteration=self.call_iterations.get(event.tool_call_id, iteration),
                async_execution_ids=self.async_execution_ids, live_signatures=self.live_signatures,
                identical=self.identical, failures=self.failures, seen=self.seen, tool_records=self.tool_records,
            )
            if event.tool_name in {"subagent_dispatch", "agent_spawn"} and isinstance(raw, dict):
                business_result = raw.get("result")
                if isinstance(business_result, dict) and business_result.get("task_id"):
                    arguments = event.arguments
                    assert arguments is not None
                    if (business_result.get("detached") is True
                            and (
                                event.tool_name == "agent_spawn"
                                or arguments.get("action") == "call"
                            )
                            and arguments.get("agent") == "task_plan"):
                        self.plan_call_id = event.tool_call_id
                    elif business_result.get("status") == "completed":
                        self.coordinator.acknowledge_sync(business_result["task_id"])
            yield event
            if self.cancel_event.is_set():
                continue
            execution_id = event.metadata["execution_id"]
            if not event.metadata.get("execution_live"):
                self.batch_dispatch_times.pop(execution_id, None)
            for entry in self.interrupt_guidance:
                if (notice := entry.observe(event, self.guidance_mailbox)) is not None:
                    yield notice
            boundary = detect_task_plan_creation_boundary(
                tool_name=event.tool_name, arguments=event.arguments or {}, result_payload=payload,
            )
            if boundary is not None:
                plan_boundary = boundary
        if self.cancel_event.is_set():
            raise RetryCancelled("用户停止了当前整合")
        return plan_boundary

    def next_turn(self):
        """Drain committed events before deciding to infer, wait or close."""
        if self.cancel_event.is_set():
            raise RetryCancelled("用户停止了当前整合")
        plan_boundary = yield from self.drain_tool_events(self.iteration)
        if self.plan_call_id and (record := self.coordinator.plan_result(self.plan_call_id)):
            self.plan_call_id = None
            if (record.get("stop_reason") == "plan_result_unverified"
                    and not (self.todo is not None and self.todo.engaged())):
                outcome = self.close_limited("plan_result_unverified", task_id=record["id"])
                yield RunEvent(type="done", metadata=outcome)
                return
            plan_boundary = detect_task_plan_creation_boundary(
                tool_name="subagent_dispatch", arguments={"action": "call", "agent": "task_plan"},
                result_payload={"ok": record["status"] == "completed", "result": delivery(record)},
            )
        if plan_boundary is not None:
            if (self.source == "web" and plan_boundary.awaiting_user_approval
                    and task_plan_auto_accept_on_timeout(self.config)):
                self.approval_timeout_plan_id = plan_boundary.plan_id
            if self.todo is not None and self.todo.engaged():
                # Plan creation finishes the plan tool, not a Run with its own Todo.
                outcome = None
            else:
                outcome = self.close_limited(
                    plan_boundary.stop_reason, task_plan_id=plan_boundary.plan_id, plan_id=plan_boundary.plan_id,
                    awaiting_user_approval=plan_boundary.awaiting_user_approval,
                )
            if (self.approval_timeout_plan_id is not None and (outcome is None or outcome["status"] == "limited")
                    and plan_boundary.revision is not None):
                PlanStore(self.root, self.user).arm_approval_timeout(
                    self.approval_timeout_plan_id, plan_boundary.revision, self.cancel_event,
                )
            if outcome is not None:
                yield RunEvent(type="done", metadata=outcome)
                return
        yield from advance_queued_guidance(
            self.guidance_source.drain(), tool_batch=self.tool_batch, batch_dispatch_times=self.batch_dispatch_times,
            async_execution_ids=self.async_execution_ids, integration=self.integration, runtime=self.tool_runtime,
            delayed=self.delayed_guidance, interrupts=self.interrupt_guidance, mailbox=self.guidance_mailbox,
            ensure_owner=self.coordinator.ensure_started,
        )
        # Child and Shell notifications are runtime state in the virtual
        # tail, not invented user history or an extra persistence mechanism.
        live, unseen = self.integration.pending()
        live_tools = self.integration.live_executions() if live and self.async_execution_ids else []
        # Async executions still hold completion, but cannot unblock a required tool.
        live_tool_waiting = bool(live) and (
            not self.async_execution_ids or any(
                execution["id"] not in self.async_execution_ids
                for execution in live_tools
            )
        )
        # A result may commit after the event drain. Apply its boundary
        # before deciding whether the now-idle integration needs inference.
        if self.tool_runtime.has_events():
            return None
        pending_handoffs = {key for entry in self.interrupt_guidance for key in entry.targets}
        allow_notifications = not (live_tool_waiting or pending_handoffs or self.tool_runtime.waiting_for_decision()
                                   or (self.fidelity is not None and live))
        plan_waiting = self.plan_call_id is not None
        if self.interrupt_guidance and allow_notifications and not plan_waiting:
            # Result events (including the original handoff receipt) have
            # passed through the normal tool path before guidance enters VIEW.
            ready = [entry.item for entry in self.interrupt_guidance]
            self.interrupt_guidance.clear()
            self.append_guidance(ready)
        children, jobs = self.coordinator.pending(), self.shell.pending()
        time_plan_pending = {child["id"] for child in children
                             if child["agent"] == "time_plan" and not plan_waiting}
        if self.delayed_guidance and allow_notifications and not plan_waiting:
            child_calls = {child["id"]: child.get("tool_call_id") for child in children}
            # A child submission can still be registering its required task.
            waiting_calls = [tool["tool_call_id"] for tool in live_tools
                             if tool["name"] in {
                                 "subagent_dispatch", "agent_spawn", "agent_resume",
                                 "agent_guide", "agent_split", "agent_status",
                                 "agent_result", "agent_cancel", "agent_list",
                                 "agent_define",
                             }]
            waiting_calls.extend(child_calls.values())
            waiting_calls.extend(child_calls.get(job.get("owner_task_id")) or job.get("tool_call_id")
                                 for job in jobs)
            waiting_batches = {self.call_iterations.get(call_id, 0) for call_id in waiting_calls}
            ready = [item for batch, item in self.delayed_guidance if batch not in waiting_batches]
            self.delayed_guidance[:] = [(batch, item) for batch, item in self.delayed_guidance
                                   if batch in waiting_batches]
            self.append_guidance(ready)
        # A dispatch receipt is not a time draft. Only explicit guidance
        # warrants another inference before the parser terminates.
        end_request = self.todo.end_request() if self.todo is not None else None
        allow_notices = allow_notifications and (not time_plan_pending or bool(self.pending_guidance))
        if self.overflow_error is None and not self.native_capacity and end_request is None:
            # Reserve only when a request is permitted. Overflow recovery
            # reuses the exact notices until the Provider accepts them.
            self.child_notice = self.coordinator.notifications(heartbeat_only=plan_waiting) if allow_notices else None
            self.shell_notice = self.shell.take() if allow_notices and not plan_waiting else None
        # A dependency can finish between the pending snapshot and notice
        # delivery; its delivered notice covers it for this request.
        if self.child_notice is not None:
            delivered_children = set(self.child_notice.get("result_ids") or ())
            children = [child for child in children if child["id"] not in delivered_children]
        if self.shell_notice is not None:
            delivered_jobs = set(self.shell.delivered)
            jobs = [job for job in jobs if job.get("job_id") not in delivered_jobs]
        dependencies_pending = bool(live or pending_handoffs or children or jobs or plan_waiting)
        unseen_async_dispatch = bool(children and unseen) and self._unseen_only_async_dispatch()
        needs_request = allow_notices and bool(
            self.continuation or self.pending_guidance or self.child_notice or self.shell_notice
            or (unseen and not unseen_async_dispatch and not (self.status_wait and children))
            or (self.final_payload is None and not dependencies_pending)
        )
        if plan_waiting:
            needs_request = allow_notifications and bool(self.child_notice)
        if end_request is not None:
            needs_request = False
        if needs_request:
            self.status_wait = False
            return _Turn(plan_waiting, dependencies_pending, bool(children))
        yield from self.wait_or_finish(dependencies_pending, jobs, pending_handoffs,
                                       allow_notifications, end_request, time_plan_pending)
        return None

    def _unseen_only_async_dispatch(self):
        records = [
            record for record in self.tool_records
            if (record.get("card_seq") or 0) > self.last_acknowledged_seq
        ]
        return bool(records) and all(
            _call_is_explicitly_async(SimpleNamespace(
                name=record.get("name", ""), arguments=record.get("arguments"),
            ))
            for record in records
        )

    def wait_or_finish(self, dependencies_pending, jobs, pending_handoffs,
                       allow_notifications, end_request, time_plan_pending):
        if dependencies_pending:
            self.integration.phase("waiting")
            pending_jobs = jobs
            if pending_jobs:
                yield RunEvent(type="background_job_progress", metadata={
                    "status": "waiting",
                    "jobs": [{"job_id": job["job_id"], "status": job["status"]}
                             for job in pending_jobs],
                })
            if not wait_for_dependencies(
                self.coordinator, cancel_event=self.cancel_event, channel=self.channel,
                integration=self.integration, tool_runtime=self.tool_runtime, shell=self.shell,
                pending_handoffs=pending_handoffs,
                allow_notifications=allow_notifications and end_request is None,
                plan_call_id=self.plan_call_id, time_plan_pending=time_plan_pending,
            ):
                if self.cancel_event.is_set():
                    raise RetryCancelled("用户停止了当前整合")
                outcome = self.close_limited("completion_deadline", **(
                    {"todo_gate_reason": "completion_deadline"} if self.todo is not None and self.todo.engaged() else {}
                ))
                yield RunEvent(type="done", usage=outcome["usage"], metadata=outcome)
                return
            return
        todo_reason = ""
        end_reason = ""
        if end_request is None:
            revision, todo_reason, proof_seq = self.todo.gate() if self.todo is not None else (None, "", 0)
            if todo_reason:
                if self.cancel_event.is_set():
                    raise RetryCancelled("用户停止了当前整合")
                assert self.todo is not None
                if self.todo.correct(revision, todo_reason, proof_seq=proof_seq):
                    self.continuation = True
                    return
        else:
            revision, end_reason = end_request
        # Atomic mailbox closure prevents acknowledged guidance from
        # landing between the final drain and terminal commit.
        last_guidance = self.guidance_source.drain_or_close()
        if last_guidance:
            self.append_guidance(last_guidance)
            self.continuation = True
            return
        if self.cancel_event.is_set():
            raise RetryCancelled("用户停止了当前整合")
        if end_request is not None:
            outcome = self.close_limited("todo_ended", expected_todo_revision=revision,
                                    todo_gate_reason="todo_ended", todo_end_reason=end_reason,
                                    text=f"Todo 提前结束：{end_reason}")
            yield RunEvent(type="done", usage=outcome["usage"], metadata=outcome)
            return
        if todo_reason:
            outcome = self.close_limited("no_progress_limit", expected_todo_revision=revision,
                                    todo_gate_reason="no_progress_limit",
                                    text="多次纠偏后仍无进展，已结束本轮；Todo 和已有验收证据已保留。")
            yield RunEvent(type="done", usage=outcome["usage"], metadata=outcome)
            return
        self.coordinator.finish("completed", defer_terminal=True)
        result = self.metadata("completed")
        if self.cancel_event.is_set():
            raise RetryCancelled("用户停止了当前整合")
        self.integration.finish("completed", final_payload=self.final_payload, metadata=result,
                                expected_todo_revision=revision, mark_session_idle=True)
        self.finished = True
        self.coordinator.finish("completed")
        result["context"].update(self.store.context_metrics(self.source, self.session_id))
        result["elapsed_ms"] = round((time.monotonic() - self.started) * 1000)
        yield RunEvent(type="done", usage=result["usage"], metadata=result)
        return

    def _memory_current(self):
        return self.memory_revision is None or self.memory.prompt_revision() == self.memory_revision

    def _replan_memory(self):
        self.memory_replans += 1
        if self.memory_replans > 2:
            raise EngineError("记忆版本持续变化，未发送旧快照，请稍后重试")
        self.continuation = True

    def exchange(self, turn: _Turn):
        plan_waiting = turn.plan_waiting
        dependencies_pending = turn.dependencies_pending
        if self.final_payload is not None:
            self.store.append(self.source, self.session_id, self.integration_id, "agent_text", self.final_payload, level="interim")
            self.final_payload = None
        self.iteration += 1
        native_tools = [] if plan_waiting else _native_tools(self.registry, self.failures.unavailable)
        request_tools = list(native_tools)
        tool_wire = [item.model_dump(mode="json", exclude_none=True) for item in request_tools]
        memory_changed = False
        if self.memory_revision is not None:
            revision = self.memory.prompt_revision()
            if revision != self.memory_revision:
                previous_prompt = self.bundle.text
                self.bundle = refresh_memory_prompt_bundle(self.bundle, self.root, self.user, self.config, memory_store=self.memory)
                memory_changed = self.bundle.text != previous_prompt
                self.memory_revision = revision

        request_system_prompt = self.bundle.text
        repair_tail = None
        if self.repair_error is not None:
            repaired = system_prompt_with_tool_argument_repair(
                self.bundle.text if self.fidelity is None else "",
                error=self.repair_error,
                retry_number=self.invalid_batches,
                schemas={tool.name: tool.parameters for tool in request_tools},
            )
            if self.fidelity is None:
                request_system_prompt = repaired
            else:
                # Native replay freezes the system prompt and tool schemas at the first ACK.
                repair_tail = repaired.lstrip()

        def dynamic_tail():
            tail = runtime_dynamic_tail(
                read_dynamic_tail(self.root, self.user, self.config, source=self.source, session_id=self.session_id),
                self.integration, self.coordinator, dispatched=self.dispatched,
                child_notice=self.child_notice, shell_notice=self.shell_notice, todo=self.todo,
                input_limit=self.input_limit, references=self.request.get("_package_reference_snapshots"),
            )
            if notice := self.failures.notice():
                tail["tool_availability"] = notice
            if repair_tail:
                tail["tool_argument_repair"] = repair_tail
            return tail

        self.media.refresh_items(self.virtual_media)
        if self.media.audit:
            yield RunEvent(type="media_input_update", metadata={"media_inputs": copy.deepcopy(self.media.audit)})
        if self.cancel_event.is_set():
            raise RetryCancelled("用户停止了当前整合")
        force_compact = bool(self.overflow_wire or self.request.get("compress") and self.iteration == 1)
        compression_trigger = "provider_overflow" if self.overflow_wire else (
            "manual" if force_compact else "occupancy")
        self.context_policy.fit_limit(self.input_limit)
        decision_deadline = time.monotonic() + float(
            self.settings.get("compression_timeout_seconds", DEFAULT_COMPRESSION_TIMEOUT_SECONDS)
        )
        prepare_args = dict(
            store=self.store, source=self.source, session_id=self.session_id, provider=self.provider, config=self.config,
            runtime=self.runtime, request_system_prompt=request_system_prompt, dynamic_tail=dynamic_tail,
            native_tools=native_tools, tool_wire=tool_wire, virtual_media=self.virtual_media, direct_input=self.direct_input,
            input_limit=self.input_limit, ratio=self.ratio, retry=self.retry, cancel_event=self.cancel_event,
            settings=self.settings, capabilities=self.reasoning.capabilities,
            force_compact=force_compact,
            skip_preventative=time.monotonic() < self.preventative_retry_at, run_id=self.run_id,
            trigger=compression_trigger, compression_started=self.compression_started,
            usage_total=self.usage_total, context_stats=self.context_stats, overflow_error=self.overflow_error,
            context_policy=self.context_policy, extract_memory=not self.coordinator.heartbeats_delivered,
            replay_scope=self.replay_scope, reasoning_effort=self.reasoning.effort,
        )
        barrier = None
        transition = None
        if self.fidelity is not None and self.virtual_media and not self.native_capacity:
            self.native_capacity = "native_virtual_input_unsupported"
        if not self.native_capacity:
            try:
                barrier = yield from prepare_runtime_request(**prepare_args, fidelity=self.fidelity)
            except CapabilityError as error:
                if self.fidelity is None or not (str(error) == "memory_prefix_changed"
                                                 or memory_changed and str(error) == "prefix_incompatible"):
                    raise
                self.native_capacity = "memory_prefix_changed"
                transition = {"from": "native", "to": "ordinary", "reason": self.native_capacity}
            except CardCapacityError as error:
                if self.fidelity is None or str(error) != "native_compaction_required":
                    raise
                self.native_capacity = "native_" + compression_trigger
        if self.native_capacity:
            from run.cards import switch_unstarted_native
            if self.cancel_event.is_set():
                raise RetryCancelled("用户停止了当前整合")
            ordinary = switch_unstarted_native(self.integration, allow_text_history=self.direct_input is not None)
            if self.cancel_event.is_set():
                raise RetryCancelled("用户停止了当前整合")
            if ordinary:
                transition = {"from": "native", "to": "ordinary", "reason": self.native_capacity}
                self.context_stats["native_transition"] = transition
                self.native_capacity = ""
                self.fidelity = None
                barrier = yield from prepare_runtime_request(**prepare_args, fidelity=None)
        if barrier is None:
            if self.integration.live_executions():
                raise CardConflictError("原生工具仍在运行，暂不能切换摘要模式")
            prepare_args.update(force_compact=True, trigger=self.native_capacity)
            barrier = yield from prepare_runtime_request(**prepare_args, retire_native=self.integration_id)
            if barrier.compaction is None:
                raise CardCapacityError("未提交决策摘要，原生续接状态保持不变")
            self.fidelity = None
            self.native_capacity = ""
            if transition:
                self.context_stats["native_transition"] = transition
        if barrier.compaction_error is not None or barrier.compaction is not None:
            self.preventative_retry_at = time.monotonic() + 60
        if self.overflow_error is not None:
            if barrier.wire_tokens >= self.overflow_wire:
                raise self.overflow_error
            yield RunEvent(type="retrying", metadata={"phase": "context_recovery",
                "retry_attempt": self.overflow_attempts, "max_retries": 3,
                "failed_request_id": self.request_diagnostics[-1]["request_id"], "committed": False})
        if self.compress_only:
            result = self.metadata("completed", compressed=barrier.compaction is not None)
            self.integration.continuation(False)
            self.integration.finish("completed", metadata=result)
            self.finished = True
            yield RunEvent(type="done", usage=result["usage"], metadata=result)
            return
        barrier = _apply_automatic_context_policy(
            barrier, context_policy=self.context_policy, input_limit=self.input_limit,
            provider=self.provider, config=self.config, runtime=self.runtime,
            capabilities=self.reasoning.capabilities, capacity=self.capacity,
            cancel_event=self.cancel_event, decision_deadline=decision_deadline, usage_total=self.usage_total,
            context_stats=self.context_stats, dynamic_tail=dynamic_tail, store=self.store, source=self.source,
            session_id=self.session_id, channel=self.channel, tool_runtime=self.tool_runtime,
        )
        # Freeze one memory generation across prefix, dynamic tail and wire. The
        # barrier may have awaited a summary; do not transmit a stale snapshot.
        if not self._memory_current():
            self._replan_memory()
            return
        todo_tail = json.loads(barrier.snapshot.dynamic_tail.payload_json).get("run_todo") or {}
        followup_id = (todo_tail.get("followup") or {}).get("id") if not plan_waiting else None
        todo_request = None
        if self.todo is not None and not plan_waiting:
            last_seq = barrier.snapshot.history.last_seq
            delivered = len(self.consumed_guidance) + sum(seq <= last_seq for seq, _ in self.pending_guidance)
            todo_request = TodoRequest(self.todo, todo_tail["revision"], todo_tail["can_create"],
                                       last_seq, self.guidance_source, delivered)
        items = list(barrier.items)
        self.media.validate_items(items, request_system_prompt, native_tools)
        request_output_limit = model_output_token_limit(
            self.reasoning.capabilities, configured=self.max_output_tokens,
            input_tokens=max(barrier.wire_tokens, barrier.occupancy.total),
        )
        native_request = build_conversation_request(
            runtime=self.runtime, system_prompt=request_system_prompt, items=items, tools=request_tools,
            max_output_tokens=request_output_limit,
            stream=bool(self.request.get("stream", self.runtime.get("stream", False))),
            reasoning_enabled=self.reasoning.enabled, reasoning_effort=self.reasoning.effort,
            capabilities=self.reasoning.capabilities,
            user=self.user, source=self.source, session_id=self.session_id, run_id=self.run_id,
            integration_id=self.integration_id, snapshot_id=barrier.snapshot.snapshot_id, iteration=self.iteration)
        if self.fidelity is not None:
            native_request = native_request.model_copy(update={
                "extensions": self.fidelity.request_extensions(barrier.snapshot),
            })
        append_request_diagnostic(self.request_diagnostics, native_request, self.bundle,
                                  iteration=self.iteration, attempt=1)
        if self.cancel_event.is_set():
            raise RetryCancelled("用户停止了当前整合")
        context_window = request_context_snapshot(
            barrier, capacity=self.capacity, compression_ratio=self.ratio, request_output_limit=request_output_limit,
            context_policy=self.context_policy, run_id=self.run_id,
        )
        context_window["runtime_model"] = self.context_model
        self.integration.request_started(context_window=context_window, context_recheck=self.context_policy.recheck)
        self.request_inflight = True
        transition_notice = ""
        if transition:
            transition_notice = {
                "memory_prefix_changed": "记忆前缀已变化，已重建普通请求。",
                "native_virtual_input_unsupported": "原生续接不支持直接媒体输入，已保留附件并改用普通模式。",
            }.get(transition["reason"], "首次原生响应超限，保留原始输入并改用普通模式。")
        yield RunEvent(type="context_window", content=transition_notice,
                       metadata={"context_snapshot": context_window, **({"native_transition": transition} if transition else {})})
        if self.cancel_event.is_set():
            raise RetryCancelled("用户停止了当前整合")
        self.observed_text.clear()
        self.observed_reasoning.clear()
        try:
            accepted, provider_retry_recovery = yield from observed_exchange(
                exchange(self.provider, native_request, self.config, root=self.root, user=self.user,
                         retry=self.retry, cancel_event=self.cancel_event, allow_interim=dependencies_pending,
                         memory_current=self._memory_current),
                store=self.store, source=self.source, session_id=self.session_id, integration_id=self.integration_id,
                integration=self.integration,
                observed_text=self.observed_text, observed_reasoning=self.observed_reasoning,
                usage_total=self.usage_total, request_diagnostics=self.request_diagnostics,
                native_request=native_request, bundle=self.bundle, iteration=self.iteration, private_replay=self.fidelity is not None,
            )
        except StaleMemorySnapshot:
            self.integration.request_finished(continuation_required=True)
            self.request_inflight = False
            self.request_diagnostics.pop()  # The pending attempt was never sent.
            self._replan_memory()
            return
        except Exception as error:
            if (self.fidelity is not None and isinstance(error, CapabilityError)
                    and str(error) == "native_replay_capacity_exceeded"):
                self._retry_after_native_capacity(str(error))
                return
            if not is_context_length_exceeded(error) or self.overflow_attempts >= 3 or self.cancel_event.is_set():
                raise
            self.integration.request_finished(continuation_required=True)
            self.request_inflight = False
            if getattr(error, "failed_usage", None):
                record_provider_request(self.usage_total, usage_from_dict(getattr(error, "failed_usage")))
            if self.fidelity is None and (self.observed_text or self.observed_reasoning):
                self.store.append(self.source, self.session_id, self.integration_id, "agent_text", {
                    "text": "".join(self.observed_text), "reasoning": "".join(self.observed_reasoning),
                    "incomplete": True, "retry_snapshot": True,
                    "request_id": getattr(error, "failed_request_id", native_request.request_id),
                }, level="interim")
                self.observed_text.clear()
                self.observed_reasoning.clear()
            self.continuation = True
            self.overflow_attempts += 1
            self.overflow_wire = barrier.wire_tokens
            self.overflow_error = error
            self.input_limit = max(1, min(self.input_limit - 1, int(self.overflow_wire * .7)))
            self.context_stats["recovery_input_limit"] = self.input_limit
            return
        self.memory_replans = 0
        yield from self.accept(turn, accepted, provider_retry_recovery, barrier, items,
                               request_tools, tool_wire, followup_id, todo_request)

    def _retry_after_native_capacity(self, reason):
        # The oversized response is not acknowledged and its calls must never execute.
        self.integration.request_finished(continuation_required=True)
        self.request_inflight = False
        self.native_capacity = reason
        self.continuation = True
        self.observed_text.clear()
        self.observed_reasoning.clear()

    def accept(self, turn: _Turn, accepted: AcceptedResponse, provider_retry_recovery: bool,
               barrier, items, request_tools, tool_wire, followup_id, todo_request):
        plan_waiting = turn.plan_waiting
        dependencies_pending = turn.dependencies_pending
        self.overflow_attempts = 0
        self.overflow_wire = 0
        self.overflow_error = None
        response = accepted.response
        self.repair_error = None
        self.context_stats["provider_latency"] = int(self.context_stats["provider_latency"]) + accepted.latency_ms
        self.context_stats["latency_unit"] = "ms"
        actual_input = response.usage.input_tokens
        if (type(actual_input) is int
                and "input_tokens" in reported_token_fields(response.usage)):
            # Only reuse the barrier's uncalibrated count for the same wire projection.
            sent = accepted.request
            tools = [tool.model_dump(mode="json", exclude_none=True) for tool in sent.tools or []]
            same = (not provider_retry_recovery and sent.system_prompt == barrier.snapshot.system_prompt
                    and sent.input == items and tools == tool_wire)
            estimated = (barrier.estimated_tokens if same and barrier.estimated_tokens > 0 else
                         estimate_request_tokens(sent.system_prompt, sent.input, tools))
            self.store.observe_usage(barrier.snapshot, request_id=sent.request_id,
                                     estimated=estimated, actual=actual_input)
        calls = [] if plan_waiting else [item for item in response.output if isinstance(item, ToolCallItem)]
        provider_argument_error = None if plan_waiting else response_invalid_tool_arguments_error(response)
        schemas = {tool.name: tool.parameters for tool in request_tools}
        for tool_name, definition in self.registry.tools.items():
            if not getattr(definition, "advertised", True):
                schemas.setdefault(definition.name, definition.input_schema)
        valid_calls, invalid_calls, invalid = partition_tool_call_batch(
            calls, schemas, registry_tools=self.registry.tools,
            native_replay=self.fidelity is not None,
        )
        response_level_argument_error = (
            provider_argument_error is not None
            and response.status in {ResponseStatus.INCOMPLETE, ResponseStatus.FAILED}
        )
        has_invalid_calls = bool(invalid_calls or provider_argument_error)
        partial_admission = (
            bool(valid_calls)
            and bool(invalid_calls)
            and not response_level_argument_error
            and not accepted.media_emitted
            and self.invalid_batches < self.argument_repairs
            and batch_can_admit_independently(calls, self.registry.tools)
        )
        invalid_batch = has_invalid_calls and not partial_admission
        try:
            _acknowledge_model_response(
                self.integration, self.fidelity, response, barrier.snapshot,
                bool(calls or provider_argument_error),
            )
        except (CapabilityError, CardConflictError) as error:
            if self.fidelity is None or str(error) not in {
                "native_replay_capacity_exceeded", "native_replay_checkpoint_capacity_exceeded",
            } or accepted.media_emitted:
                raise
            record_provider_request(self.usage_total, usage_from_dict(
                response.usage.model_dump(mode="json", exclude_none=True)))
            self._retry_after_native_capacity(str(error))
            return
        self.request_inflight = False
        self.last_acknowledged_seq = barrier.snapshot.history.last_seq
        self.coordinator.acknowledge()
        self.shell.acknowledge()
        if self.time_plan_calls.keys() - self.ready_time_writes:
            self.ready_time_writes.update(delivered_time_plan_writes(
                self.time_plan_calls, self.coordinator.children(), barrier.snapshot.history.cards,
                self.child_notice["result_ids"] if self.child_notice else (),
            ))
        # A valid response consumes transient media once; invalid batches
        # retain the original input for correction, with RAW unchanged.
        if not invalid_batch:
            self.media.acknowledge()
            self.virtual_media.clear()
            self.direct_input = None
            if followup_id is not None and self.todo is not None:
                self.todo.acknowledge(followup_id)
        if self.media.audit:
            yield RunEvent(type="media_input_update", metadata={"media_inputs": copy.deepcopy(self.media.audit)})
        for seq, item in list(self.pending_guidance):
            if seq <= barrier.snapshot.history.last_seq:
                detail = {**item.history_detail(), "ok": True, "status": "applied"}
                self.consumed_guidance.append(detail)
                self.pending_guidance.remove((seq, item))
                yield RunEvent(type="guidance_applied", content=item.display_text, metadata=detail)
        record_provider_request(self.usage_total, usage_from_dict(
            response.usage.model_dump(mode="json", exclude_none=True)))
        interim_payload, self.final_payload = response_payloads(
            response, model=self.runtime["model"],
            allow_final=not dependencies_pending, private_replay=self.fidelity is not None,
        )
        if calls and interim_payload and self.replay_scope and self.fidelity is None:
            interim_payload["reasoning_scope"] = self.replay_scope
        for payload in (interim_payload, self.final_payload):
            if payload is not None:
                self.all_text.append(payload["text"])
                self.all_reasoning.append(payload["reasoning"])
        if interim_payload is not None:
            self.store.append(self.source, self.session_id, self.integration_id, "agent_text", interim_payload, level="interim")
        if interim_payload is not None or self.final_payload is not None:
            # The typed response now owns these deltas: the interim card is
            # durable and the final candidate is buffered separately.
            self.observed_text.clear()
            self.observed_reasoning.clear()
        if invalid_batch:
            # Record what the model requested and why no tool ran. Correction
            # is a new inference over these facts; no integration/tool replay.
            for call in calls:
                self.tool_runtime.record(call, {
                    "ok": False, "execution": {"executed": False},
                    "error": {"code": "invalid_tool_batch",
                              "message": "整批未执行。请按当前工具 Schema 修正参数后重新提出调用。"},
                }, status="invalid_arguments")
            # The supervisor already owns the wait. Never execute or replay a rejected
            # batch; only a lone status query may fall back to child notifications.
            if (turn.children_pending and not accepted.media_emitted and (
                (len(calls) == 1 and not provider_argument_error and is_subagent_status(calls[0]))
                or (not calls and (provider_argument_error or {}).get("subagent_status_only") is True)
            )):
                self.invalid_batches = 0
                self.final_payload = None
                self.continuation = False
                self.status_wait = True
                return
            self.invalid_batches += 1
            detail = provider_argument_error or invalid or {}
            if accepted.media_emitted or self.invalid_batches > self.argument_repairs:
                hint = tool_argument_repair_hint(detail, schemas)
                reason = ("本次响应已发布媒体，未自动纠错" if accepted.media_emitted
                          else f"工具参数未通过校验（已纠错 {self.invalid_batches - 1} 次）")
                raise ProviderResponseError({
                    **detail, "code": "invalid_tool_arguments", "retryable": False,
                    "message": f"{reason}；失败批次未执行。{hint}",
                }, failed_request_id=accepted.request.request_id)
            self.argument_corrections += 1
            self.repair_error = detail
            self.continuation = True
            self.observed_text.clear()
            self.observed_reasoning.clear()
            return
        if partial_admission:
            if self.cancel_event.is_set():
                raise RetryCancelled("用户停止了当前整合")
            invalid_diagnostics = (invalid or {}).get("invalid_tool_calls") or []
            invalid_receipts: dict[str, dict[str, Any]] = {}
            for index, call in enumerate(invalid_calls):
                diag = invalid_diagnostics[index] if index < len(invalid_diagnostics) else None
                call_hint = tool_argument_repair_hint(
                    {"incomplete_details": {"invalid_tool_calls": [diag]}} if diag else (invalid or {}),
                    schemas,
                )
                message = "该调用参数未通过校验，未执行；同批其他独立合法调用已照常执行。请按当前工具 Schema 修正该调用参数后重新提出。"
                if call_hint:
                    message = f"{message} {call_hint}"
                invalid_receipts[call.call_id] = {
                    "ok": False, "execution": {"executed": False},
                    "error": {"code": "invalid_tool_arguments", "message": message},
                }
            self.dispatch_tool_batch(
                calls, iteration=self.iteration, retry_recovery=provider_retry_recovery,
                todo_request=todo_request, invalid_receipts=invalid_receipts,
            )
            self.invalid_batches += 1
            self.argument_corrections += 1
            # Native replay freezes the system-prompt digest; keep it unchanged
            # and rely on the per-call repair hint embedded in each tool_result.
            if self.fidelity is None:
                self.repair_error = {**(invalid or provider_argument_error or {}), "partial_batch": True}
            self.continuation = True
            self.observed_text.clear()
            self.observed_reasoning.clear()
            return
        self.invalid_batches = 0
        self.continuation = self.dispatch_tool_batch(
            calls, iteration=self.iteration, retry_recovery=provider_retry_recovery, todo_request=todo_request,
        )
        self.observed_text.clear()
        self.observed_reasoning.clear()

    def fail(self, error: BaseException):
        # An iterator being closed cannot accept a final progress event.
        if self.compression_started and isinstance(error, Exception):
            yield compression_failure_event(
                error, run_id=self.run_id, trigger=str(self.compression_started.get("trigger") or "occupancy"),
                history_tokens_before=int(self.compression_started.get("history_tokens_before") or 0),
                absorbed_cards=int(self.compression_started.get("absorbed_cards") or 0),
            )
            self.compression_started.clear()
        if error is not self.overflow_error and getattr(error, "failed_usage", None):
            record_provider_request(self.usage_total, usage_from_dict(getattr(error, "failed_usage")))
        account_compression_failure(error, self.usage_total, self.context_stats)
        self.cleanup_attempted = True
        failed_integration = self.runtime_state.get("integration")
        failed_tool_runtime = self.runtime_state.get("tool_runtime")
        persist = self.persist_guidance if self.initialized else None
        self.finished, failure_events = finalize_failure(
            error, integration=failed_integration, finished=self.finished, tool_runtime=failed_tool_runtime,
            request_inflight=self.request_inflight, preparing_guidance=self.preparing_guidance,
            interrupt_guidance=self.interrupt_guidance, delayed_guidance=self.delayed_guidance,
            pending_guidance=self.pending_guidance, channel=self.channel, persist_guidance=persist,
            cancel_event=self.cancel_event, coordinator=getattr(self, "coordinator", None),
            media=getattr(self, "media", None), final_payload=self.final_payload,
            observed_text=self.observed_text, observed_reasoning=self.observed_reasoning, usage_total=self.usage_total,
            context_stats=self.context_stats, request_diagnostics=self.request_diagnostics, started=self.started,
            clock=time.monotonic, consumed_guidance=self.consumed_guidance, todo=self.todo,
            argument_corrections=self.argument_corrections,
            integration_id=self.integration_id, metadata=self.metadata if self.initialized else None,
        )
        yield from failure_events

    def close(self) -> None:
        if not self.finished and not self.cleanup_attempted and self.initialized:
            _cancel_open_run(self.integration, self.tool_runtime, self.coordinator, self.cancel_event,
                             request_inflight=self.request_inflight, final_payload=self.final_payload, started=self.started)
        try:
            _close(self.channel)
        except Exception:
            logging.getLogger(__name__).exception("CardStream guidance mailbox cleanup failed")
