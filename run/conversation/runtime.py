"""Public conversation entry points. CardStream is the only execution path."""
from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading
from typing import Any, AsyncGenerator, Callable, Generator
from uuid import uuid4

from events import TERMINAL_EVENTS, RunEvent, error_event
from provider.factory import create_provider
from provider.request_scope import provider_priority, provider_request_scope
from run.config import project_root
from run.infra import EngineError
from run.retry import view_from_event
from run.tools import discover_tools
from run.conversation.request_input import required_text
from run.conversation.session_runtime import session_lock


def iter_request_events(
    request: dict[str, Any], *, root: Path | None = None,
    provider_factory: Callable = create_provider,
    tool_registry_factory: Callable = discover_tools,
    cancel_event: threading.Event | None = None,
) -> Generator[RunEvent, None, None]:
    from run.conversation.main_orchestration import run_conversation
    from run.agents import SessionExecutionBusyError

    request = dict(request)
    request.setdefault("_agent_root_task_id", f"main-task-{uuid4().hex}")
    try:
        base = (root or project_root()).resolve()
        user, source, session_id = (required_text(request, key) for key in ("user", "source", "session_id"))
        lock = session_lock(base, user, source, session_id)
        if not lock.wait_for_writer(cancel_event):
            yield RunEvent(type="done", metadata={
                "status": "cancelled", "cancelled": True, "committed": False,
                "stop_reason": "user_emergency_stop",
            })
            return
    except Exception as error:
        event = error_event(error, phase="request")
        event.metadata.update(committed=False, retryable=False)
        if isinstance(error, SessionExecutionBusyError):
            event.metadata["status"] = "busy"
        yield event
        return

    def scope():
        return provider_request_scope(base, user, source, session_id)

    iterator = run_conversation(
        request, root=base, provider_factory=provider_factory,
        tool_registry_factory=tool_registry_factory,
        cancel_event=cancel_event or threading.Event(),
    )
    sequence = 0
    try:
        while True:
            # No ContextVar remains set across yield; interleaved runs do not
            # inherit another conversation's identity or scheduling priority.
            with scope(), provider_priority(0):
                event = next(iterator, None)
            if event is None:
                return
            event.event_id = event.event_id or f"run_evt_{uuid4().hex}"
            event.run_sequence = sequence
            if event.sequence is None:
                event.sequence = sequence
            event.metadata.setdefault("run_id", str(request.get("run_id") or ""))
            sequence += 1
            yield event
    finally:
        try:
            with scope(), provider_priority(0):
                iterator.close()
        finally:
            lock.release()
            if reference_run := request.get("_resumed_package_references"):
                from store.runtime.references import worker_finished
                from store.runtime.state import State
                try:
                    worker_finished(State(base), user, reference_run)
                except Exception:
                    logging.getLogger(__name__).exception("未能结算已恢复运行的能力包占用：%s", reference_run)


async def stream_request(
    request: dict[str, Any], *, root: Path | None = None,
    provider_factory: Callable = create_provider,
    tool_registry_factory: Callable = discover_tools,
    cancel_event: threading.Event | None = None,
) -> AsyncGenerator[RunEvent, None]:
    stopped = cancel_event or threading.Event()
    iterator = iter_request_events(
        request, root=root, provider_factory=provider_factory,
        tool_registry_factory=tool_registry_factory, cancel_event=stopped,
    )
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="conversation-stream")
    loop = asyncio.get_running_loop()
    try:
        while True:
            event = await loop.run_in_executor(executor, next, iterator, None)
            if event is None:
                break
            yield event
    finally:
        stopped.set()
        try:
            await asyncio.shield(loop.run_in_executor(executor, iterator.close))
        finally:
            executor.shutdown(wait=False)


def handle_request(
    request: dict[str, Any], *, event_callback: Callable[[RunEvent], None] | None = None, **kwargs,
) -> dict[str, Any]:
    final = None
    for event in iter_request_events(request, **kwargs):
        if event_callback is not None:
            event_callback(event)
        if event.type in TERMINAL_EVENTS and (final is None or final.type != "error"):
            final = event
    if final is None:
        raise EngineError("运行在完成前结束", execution_unconfirmed=True)
    metadata = final.metadata
    status = str(metadata.get("status") or "failed")
    detail = final.error or metadata.get("error")
    if final.type == "error" or status != "completed" or detail:
        failure = final.internal.get("terminal_failure") or view_from_event(final)
        message = detail.get("message") if isinstance(detail, dict) else None
        raise EngineError(
            str(message or f"运行未成功完成（{status}）"),
            status=status if status != "completed" else "failed", terminal_event=final.type,
            failure=failure,
            failed_request_id=str(metadata.get("failed_request_id") or final.internal.get("failed_request_id")
                                  or final.request_id)[:160],
            partial_response=metadata.get("partial_response") is True or final.internal.get("partial_response") is True,
            execution_unconfirmed=bool(
                metadata.get("unfinished_task_count") or metadata.get("unfinished_tasks")
                or metadata.get("stop_reason") == "stop_exit_unconfirmed"
                or metadata.get("terminal_committed") is False and metadata.get("integration_id")
            ),
        )
    return dict(final.metadata)


def compress_context(request: dict[str, Any], **kwargs) -> dict[str, Any]:
    return handle_request({**request, "prompt": "", "compress_only": True, "compress": True}, **kwargs)
