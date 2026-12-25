"""SSE chat stream orchestration and active-run state."""

from __future__ import annotations

import copy
import logging
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable
from events import RunEvent
from web.services.run_events import RunEventJournal, publish_run_event
from run.conversation import GuidanceMailbox, guidance_failure_details
from web.constants import _WORKER_DONE
from web.errors import ConflictError, InvalidRequestError, TooManyChatsError

from web.services.run_orchestration import run_source as _run_source_impl
from web.services.event_stream import QueueEventStream


@dataclass(slots=True)
class ActiveRun:
    run_id: str
    user: str
    session_id: str
    source: str = "web"
    cancel_event: threading.Event = field(default_factory=threading.Event)
    guidance: GuidanceMailbox = field(default_factory=lambda: GuidanceMailbox(maxsize=8))
    started_at: float = field(default_factory=time.monotonic)
    journal: RunEventJournal = field(default_factory=RunEventJournal)
    on_finish: Callable[[], None] | None = None
    stop_owned: Callable[[], None] | None = None

    def bind_owned_stop(self, callback: Callable[[], None]) -> None:
        self.stop_owned = callback
        if self.cancel_event.is_set():
            callback()


def stream_chat(
    service,
    user: Any,
    session_id: Any,
    prompt: Any,
    *,
    cancel_event: threading.Event,
    run_id: Any = "",
    content: Any = None,
    uploaded_files: Any = None,
    upload_checksums: dict[str, str] | None = None,
    capability_references: Any = None,
    task_plan_id: str = "",
    task_plan_mode: str = "",
    source: Any = "web",
    client_id: Any = "",
    on_finish: Callable[[], None] | None = None,
    plan_start: Callable[[], str] | None = None,
) -> QueueEventStream:
    name = service.require_user(user)
    normalized_source = service.require_source(source)
    normalized_session = service.require_session_id(session_id)
    normalized_client = service.require_client_id(client_id)
    if not isinstance(prompt, str):
        raise InvalidRequestError("prompt 必须是字符串")
    normalized_prompt = prompt.strip()
    normalized_content = service.require_content(content)
    normalized_uploaded_files = service.require_uploaded_files(name, uploaded_files, checksums=upload_checksums)
    if not normalized_prompt and not normalized_content and not normalized_uploaded_files:
        raise InvalidRequestError("prompt、content 和 uploaded_files 不能同时为空")
    normalized_run_id = (
        service.require_run_id(run_id) if run_id else f"run_{uuid.uuid4().hex}"
    )
    gate = service._get_chat_gate(name)
    if not gate.acquire(cancel_event=cancel_event):
        if cancel_event.is_set():
            raise ConflictError("聊天请求已取消")
        raise TooManyChatsError(
            "当前用户并发聊天或等待队列已满，请稍后重试",
            retry_after=gate.pending_timeout,
        )
    active = ActiveRun(
        normalized_run_id,
        name,
        normalized_session,
        source=normalized_source,
        cancel_event=cancel_event,
        on_finish=on_finish,
    )
    with service._active_runs_lock:
        if normalized_run_id in service._active_runs or normalized_run_id in service._finished_runs:
            gate.release()
            raise ConflictError(f"run_id 已在使用：{normalized_run_id}")
        service._active_runs[normalized_run_id] = active
        service._touch_session_lease_locked(
            name, normalized_source, normalized_session, normalized_client
        )
    request = {
        "user": name,
        "source": normalized_source,
        "session_id": normalized_session,
        "prompt": normalized_prompt,
        "content": normalized_content,
        "uploaded_files": normalized_uploaded_files,
        "stream": True,
        "run_id": normalized_run_id,
        "_guidance_queue": active.guidance,
        "_bind_owned_stop": active.bind_owned_stop,
        "_history_active_key": service._interactive_active_key(
            name, normalized_client, source=normalized_source
        ),
    }
    if capability_references:
        from store.runtime import references
        try:
            if normalized_source != "web" or task_plan_id:
                raise InvalidRequestError("结构化能力包引用仅支持网页普通对话")
            task_id = f"main-task-{uuid.uuid4().hex}"
            integration, snapshots = references.acquire(
                service.market, name, normalized_source, normalized_session, normalized_run_id, task_id,
                capability_references, cancel_event=cancel_event,
            )
        except BaseException:
            with service._active_runs_lock:
                service._active_runs.pop(normalized_run_id, None)
            gate.release()
            raise
        request.update(_agent_root_task_id=task_id, _reference_integration_id=integration,
                       _package_reference_snapshots=snapshots, _user_metadata={
                           "capability_references": [references.public_snapshot(row) for row in snapshots],
                       })

        def finish_references():
            try:
                references.worker_finished(service.market.state, name, normalized_run_id)
            except Exception:
                logging.getLogger(__name__).exception("未能结算能力包占用：%s", normalized_run_id)
            finally:
                if on_finish:
                    on_finish()
        active.on_finish = finish_references
    if task_plan_id:
        request["_task_plan_id"] = task_plan_id
        request["_task_plan_mode"] = task_plan_mode or "agent_managed"
    if service._router_ref is not None:
        transport_registry = getattr(service._router_ref, "transports", None)
        if transport_registry is not None:
            request["_transport_registry"] = transport_registry
            # Run 生成器拥有线程仿射 RLock。  它的 next()/close()
            # 因此，调用必须保留在一个专用工作线程上
            # 在 asyncio.to_thread 工作线程之间跳转。
    output: queue.Queue[RunEvent | BaseException | object] = queue.Queue(maxsize=32)
    consumer_closed = threading.Event()
    progress_closed = threading.Event()

    def put(value: RunEvent | BaseException | object) -> bool:
        provisional_error = (
            isinstance(value, RunEvent)
            and value.type == "error"
            and value.metadata.get("retryable") is True
            and value.metadata.get("committed") is False
        )
        terminal_value = (
            value is _WORKER_DONE
            or isinstance(value, BaseException)
            or (
                isinstance(value, RunEvent)
                and value.type in {"done", "error"}
                and not provisional_error
            )
        )
        if terminal_value:
            progress_closed.set()
            # Close the current mailbox before publishing the terminal
            # value.  Otherwise a control request that races with a final
            # SSE event could be acknowledged as accepted and then be
            # silently discarded by the worker's cleanup.
            with service._active_runs_lock:
                pending = active.guidance.close_and_drain()
            if pending and isinstance(value, RunEvent):
                value.metadata["guidance_details"] = [
                    *value.metadata.get("guidance_details", []),
                    *guidance_failure_details(pending, "web_run_ended"),
                ]
        if isinstance(value, RunEvent):
            # Scope and replay include the final mailbox disposition.
            value = publish_run_event(service, active, value)
        while True:
            if consumer_closed.is_set():
                # A detached HTTP consumer does not cancel the Run. Drain
                # the source so its normal terminal and persistence logic runs.
                return True
            try:
                output.put(value, timeout=0.1)
                return True
            except queue.Full:
                continue

    def subagent_event(event: RunEvent) -> None:
        if progress_closed.is_set():
            return
        metadata = event.metadata or {}
        if metadata.get("parent_run_id") and metadata["parent_run_id"] != active.run_id:
            return
        if metadata.get("phase") != "subagent":
            return
        # Progress is UI-only: never forward prompts, reasoning, tool arguments,
        # results, errors or arbitrary provider metadata from a child agent.
        safe: dict[str, Any] = {"phase": "subagent"}
        for key in ("agent", "task_id", "status", "tool_name"):
            value = metadata.get(key)
            if isinstance(value, str):
                safe[key] = value[:160]
        for key in ("iteration", "tool_count", "next_attempt"):
            value = metadata.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                safe[key] = max(0, value)
        if metadata.get("heartbeat") is True:
            elapsed = metadata.get("elapsed_seconds")
            if (type(elapsed) is int or type(elapsed) is float) and 0 <= elapsed < float("inf"):
                safe.update(heartbeat=True, elapsed_seconds=elapsed)
        put(RunEvent(type="subagent_progress", tool_call_id=event.tool_call_id, metadata=safe))

    request["_subagent_event_callback"] = subagent_event
    worker = threading.Thread(
        target=_run_source_impl,
        kwargs={
            "service": service,
            "request": request,
            "active": active,
            "normalized_run_id": normalized_run_id,
            "normalized_source": normalized_source,
            "normalized_session": normalized_session,
            "name": name,
            "cancel_event": cancel_event,
            "put": put,
            "release_slot": gate.release,
            "plan_start": plan_start,
        },
        name=f"web-run-{name}-{normalized_session}",
        daemon=True,
    )
    try:
        worker.start()
    except BaseException:
        with service._active_runs_lock:
            service._active_runs.pop(normalized_run_id, None)
        gate.release()
        if capability_references and active.on_finish:
            active.on_finish()
        raise

    def release_consumer() -> None:
        # Run ownership, guidance and execution quota survive HTTP disconnects.
        # The worker releases them when its execution actually ends.
        pass

    return QueueEventStream(
        output, _WORKER_DONE, consumer_closed, cancel_event, release_consumer,
    )
