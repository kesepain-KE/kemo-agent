"""Execution IDs and late-result routing independent of context visibility."""
from __future__ import annotations

import copy
from contextlib import nullcontext
from dataclasses import replace
import logging
from multiprocessing.util import Finalize, is_exiting
import queue
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Literal

from events import RunEvent
from run.cards import Card, IntegrationStore, UsageScope
from run.infra import diagnostic_text
from run.retry import HOST_CONTROL_EXCEPTIONS
from run.tools import (
    ToolCancelledError, ToolTimeoutError, _CancellationSignal, _is_foreground_shell_run,
    execute_tool, tool_result_payload,
)
from run.tools.errors import STOP_CLEANUP_SECONDS

if TYPE_CHECKING:
    from run.tools.foreground_handoff import ForegroundHandoff


class _ToolExecution:
    """The original execution thread remains the sole owner after handoff."""

    def __init__(self, run_cancel: _CancellationSignal, runtime_changed: threading.Event,
                 publish_recovered_handoff: Callable[[Card], None], *,
                 name: str, permission: str, transform=None):
        self._run_cancel = run_cancel
        self._publish_recovered_handoff = publish_recovered_handoff
        self._runtime_changed = runtime_changed
        self._cancel = threading.Event()
        self._changed = threading.Condition()
        self._command_started: dict[str, Any] | None = None
        self.name = name
        self.requires_confirmation = permission != "read"
        self.handoff_blocked = transform is not None
        self.guidance_cancelled = False
        self._terminal_claimed = False
        self._preparing_handoff = False
        self._handoff_job: ForegroundHandoff | None = None
        self._handoff_card: Card | None = None
        self._next_cancel_poll = 0.0
        self._reply: tuple[Any, BaseException | None] | None = None
        self.root_task_id = ""

    def command_started(self, notice: dict[str, Any]) -> None:
        with self._changed:
            self._command_started = notice
            self._runtime_changed.set()

    def block_handoff(self) -> None:
        with self._changed:
            self.handoff_blocked = True
            self._runtime_changed.set()

    def claim_terminal(self) -> None:
        # Claim before cleanup, which may take time even after a reply arrived.
        with self._changed:
            self._terminal_claimed = True

    def is_set(self) -> bool:
        with self._changed:
            if self._cancel.is_set():
                return True
            job = self._handoff_job
            if job is None:
                return self._run_cancel.is_set()
            # A committed background job is stopped through its own record.
            now = time.monotonic()
            if now < self._next_cancel_poll:
                return False
            self._next_cancel_poll = now + .2
        if job.cancel_requested():
            self.request_cancel()
            return True
        return False

    def request_cancel(self) -> None:
        with self._changed:
            self._cancel.set()

    def stop_for_guidance(self) -> bool:
        with self._changed:
            if self._terminal_claimed or self._handoff_job is not None:
                return False
            self.guidance_cancelled = True
            self._cancel.set()
            return True

    def _has_handoff_job(self) -> bool:
        with self._changed:
            return self._handoff_job is not None

    def _recover_handoff_card(self, job: ForegroundHandoff) -> Card | None:
        # The caller holds _changed, so at most one observer publishes a
        # receipt recovered from an uncertain commit.
        if self._handoff_card is None:
            card = job.receipt()
            if card is not None:
                self._handoff_card = card
                self._publish_recovered_handoff(card)
        return self._handoff_card

    def close(self) -> None:
        # Shutdown only asks the execution thread to cancel. That thread still
        # owns IPC, group cleanup and PID release.
        self.request_cancel()
        with self._changed:
            self._changed.wait_for(lambda: self._reply is not None)

    def subscribe(self) -> _ShellReply:
        return _ShellReply(self)

    def _settle(self, value: Any, error: BaseException | None) -> None:
        with self._changed:
            self._terminal_claimed = True
            job, card = self._handoff_job, self._handoff_card
        try:
            # Never acquire the user metadata lock while holding _changed.
            # A terminal claim prevents a new commit while this write runs.
            if job is not None and card is None:
                from run.tools.foreground_handoff import ShellHandoffUncertain
                try:
                    with self._changed:
                        card = self._recover_handoff_card(job)
                        if card is None:
                            self._handoff_job = None
                except Exception as exc:
                    # Preserve the terminal snapshot behind the same visibility
                    # gate. A failed read is not proof that we can publish anew.
                    job.finish(value, error)
                    raise ShellHandoffUncertain("无法核对原工具移交回执") from exc
                if card is None:
                    try:
                        job.discard()
                    except OSError:
                        logging.getLogger(__name__).exception("未提交的工具移交记录无法撤销")
                    job = None
            if job is not None:
                job.finish(value, error)
        except BaseException as exc:
            error = exc
            raise
        finally:
            with self._changed:
                self._reply = (value, error)
                self._changed.notify_all()

    def drive(self, invoke: Callable[[], Any]) -> Any:
        # Run before multiprocessing joins children or releases its Event
        # resources. A daemon thread alone is not a shutdown guarantee.
        shutdown = Finalize(None, self.close, exitpriority=1)
        try:
            if is_exiting():
                self.request_cancel()
            value = invoke()
        except BaseException as error:
            self._settle(None, error)
            if not self._has_handoff_job():
                raise
            return None
        else:
            self._settle(value, None)
            return value
        finally:
            shutdown.cancel()


class _ShellExecution(_ToolExecution):
    """Shell readiness is signalled by the command, not just its worker."""


class _ShellReply:
    def __init__(self, execution: _ToolExecution):
        self._execution = execution
        self._subscribed = True

    def wait_reply(self, timeout: float | None = None) -> Any:
        """Return the original outcome, or None if this waiter unsubscribed."""
        execution = self._execution
        with execution._changed:
            if not execution._changed.wait_for(
                lambda: not self._subscribed or execution._reply is not None, timeout,
            ):
                raise TimeoutError("等待前台 Shell 结果超时")
            if not self._subscribed:
                return None
            reply = execution._reply
        assert reply is not None
        value, error = reply
        if error is not None:
            raise error
        return value

    def unsubscribe(self) -> None:
        with self._execution._changed:
            self._subscribed = False
            self._execution._changed.notify_all()


class ToolRuntime:
    """Tools execute once; a watchdog response is not an execution exit."""

    def __init__(self, integration: IntegrationStore, *, cancel_event=None):
        self.integration = integration
        self.cancel_event = cancel_event or threading.Event()
        self._events: queue.Queue[RunEvent | BaseException] = queue.Queue()
        self._publish_lock = threading.Lock()
        self.changed = threading.Event()
        self._decision_lock = threading.Lock()
        self._decision_sequences: set[int] = set()
        self._has_decisions = False
        self._executions: dict[str, _ToolExecution] = {}

    def tool_execution(self, execution_id: str) -> _ToolExecution | None:
        with self._publish_lock:
            return self._executions.get(execution_id)

    def shell_execution(self, execution_id: str) -> _ShellExecution | None:
        owner = self.tool_execution(execution_id)
        return owner if isinstance(owner, _ShellExecution) else None

    def shell_handoff_state(self, execution_id: str) -> Literal["ready", "waiting"] | None:
        owner = self.shell_execution(execution_id)
        if owner is None:
            return None
        return "ready" if self.guidance_handoff_state(execution_id) in {"ready", "confirm"} else "waiting"

    def handoff_shell(self, execution_id: str) -> dict[str, Any] | None:
        return self._commit_handoff(execution_id)

    def guidance_handoff_state(self, execution_id: str) -> Literal["ready", "confirm", "waiting", "unavailable"]:
        owner = self.tool_execution(execution_id)
        if owner is None:
            return "waiting" if self.has_events() else "unavailable"
        with owner._changed:
            if owner._terminal_claimed or owner._preparing_handoff or owner._handoff_job is not None:
                return "waiting"
            if owner.handoff_blocked:
                return "unavailable"
            if owner._command_started is None:
                return "waiting"
            return "confirm" if owner.requires_confirmation else "ready"

    def handoff_tool(self, execution_id: str) -> dict[str, Any] | None:
        if self.shell_execution(execution_id) is not None:
            return self.handoff_shell(execution_id)
        return self._commit_handoff(execution_id)

    def handoff_in_progress(self, execution_id: str) -> bool:
        owner = self.tool_execution(execution_id)
        return owner is not None and owner._has_handoff_job()

    def stop_for_guidance(self, execution_id: str) -> bool:
        owner = self.tool_execution(execution_id)
        if owner is not None:
            return owner.stop_for_guidance()
        from run.tools.user_decisions import DecisionClosedError, DecisionNotFoundError, DecisionStore

        with self._decision_lock:
            try:
                DecisionStore(self.integration.store).settle(
                    self.integration.source, self.integration.session_id, execution_id,
                    integration_id=self.integration.id, status="cancelled",
                    resolution="用户引导已关闭此问题",
                )
            except (DecisionClosedError, DecisionNotFoundError):
                return False
        self.changed.set()
        return True

    def _commit_handoff(self, execution_id: str) -> dict[str, Any] | None:
        """Commit the original call's one foreground receipt, without replay."""
        from run.history import index_lock
        from run.tools.background_jobs import _jobs_dir, _reconcile_stale_jobs
        from run.tools.foreground_handoff import ForegroundHandoff, ShellHandoffUncertain, find_handoff_receipt

        integration = self.integration
        root, user = integration.store.root, integration.store.user
        owner = self.tool_execution(execution_id)
        if owner is None:
            card = find_handoff_receipt(
                root, user, integration.source, integration.session_id, integration.id,
                integration.generation, execution_id,
            )
            return card.raw_payload["result"] if card is not None else None
        with owner._changed:
            owner._changed.wait_for(lambda: not owner._preparing_handoff)
            if owner._handoff_job is not None:
                try:
                    card = owner._recover_handoff_card(owner._handoff_job)
                except Exception as exc:
                    raise ShellHandoffUncertain("无法核对原工具移交回执") from exc
                return card.raw_payload["result"] if card is not None else None
            notice = owner._command_started
            if notice is None or owner.handoff_blocked or owner._terminal_claimed or owner.is_set():
                return None
            owner._preparing_handoff = True

        try:
            _reconcile_stale_jobs(root, user, _jobs_dir(root, user))
            with index_lock(root, user):
                job = ForegroundHandoff.prepare(
                    integration, execution_id, notice, root_task_id=owner.root_task_id,
                    **({} if isinstance(owner, _ShellExecution) else {"tool_name": owner.name}),
                )
                keep_record = False
                try:
                    with owner._changed, self._publish_lock:
                        if owner._command_started is not notice or owner._terminal_claimed or owner.is_set():
                            return None
                        next_action = (
                            {"name": "process_status", "arguments": {
                                "process_id": job.job_id,
                            }}
                            if owner.name == "exec" else
                            {"name": "shell", "arguments": {
                                "action": "status", "job_id": job.job_id,
                            }}
                        )
                        receipt = {
                            "ok": True, "status": "handed_off", "job_id": job.job_id,
                            "process_id": job.job_id,
                            "message": "原工具调用已转为后台作业。请按新的用户引导继续，不要重复执行原调用。",
                            "next_action": next_action,
                        }
                        interrupted = None
                        try:
                            with integration.store.db(write=True) as db:
                                if owner.is_set():
                                    return None
                                card = integration.tool_result(
                                    execution_id, receipt, status="handed_off", execution_live=False,
                                    duration_ms=round((time.monotonic() - notice["started_at"]) * 1000),
                                    transaction=db,
                                )
                        except BaseException as error:
                            # A writer can fail after SQLite committed. The
                            # original result event, not a file flag, decides.
                            try:
                                card = job.receipt()
                            except Exception as exc:
                                owner._handoff_job = job
                                keep_record = True
                                if not isinstance(error, Exception):
                                    raise error from exc
                                raise ShellHandoffUncertain("无法核对原工具移交回执") from exc
                            if card is None:
                                raise
                            if not isinstance(error, Exception):
                                interrupted = error
                        owner._handoff_job, owner._handoff_card = job, card
                        keep_record = True
                        self._publish_card(card)
                        self.changed.set()
                        if interrupted is not None:
                            raise interrupted
                        return card.raw_payload["result"]
                finally:
                    if not keep_record:
                        job.discard()
        finally:
            with owner._changed:
                owner._preparing_handoff = False
                owner._changed.notify_all()

    def _publish_recovered_handoff(self, card: Card) -> None:
        with self._publish_lock:
            self._publish_card(card)
            self.changed.set()

    def start(self, call, definition, *, context: dict[str, Any], timeout: float,
              transform=None) -> str:
        is_question = call.name == "user_decision" and call.arguments.get("action") == "ask"
        with (self._decision_lock if is_question else nullcontext()):
            return self._start(call, definition, context=context, timeout=timeout, transform=transform)

    def _start(self, call, definition, *, context: dict[str, Any], timeout: float,
               transform=None) -> str:
        if self.cancel_event.is_set():
            raise ToolCancelledError("工具调用未派发：所属回合已停止")
        original = {"name": call.name, "arguments": copy.deepcopy(call.arguments)}
        execution, created = self.integration.register_tool(call.call_id, original)
        if created:
            context = dict(context)
            if isinstance(context.get("usage_scope"), UsageScope):
                context["usage_scope"] = replace(
                    context["usage_scope"], execution_id=execution["execution_id"],
                )
            if isinstance(context.get("shell_ownership"), dict):
                context["shell_ownership"] = {
                    **context["shell_ownership"],
                    "cardstream_integration_id": self.integration.id,
                    "cardstream_generation": self.integration.generation,
                    "cardstream_meter_key": self.integration.store.meter.key,
                    "original_execution_id": execution["execution_id"],
                    "original_call": original, "tool_call_id": call.call_id,
                }
            with self._publish_lock:
                self._events.put(RunEvent(
                    type="tool_call_start", tool_call_id=call.call_id,
                    tool_name=call.name, arguments=call.arguments,
                    metadata={"execution_id": execution["execution_id"], "status": "running",
                              "execution_live": True},
                ))
                self.changed.set()
            decision_wait = (call.name == "user_decision" and call.arguments.get("action") == "get"
                             and call.arguments.get("wait") is True)
            if call.name == "user_decision" and not decision_wait:
                # Ask (including mode=wait) and ordinary queries stay on the short DB path.
                started = time.monotonic()
                try:
                    value = definition.load_callable()(
                        **call.arguments,
                        context={**context, "decision_execution_id": execution["execution_id"]},
                    )
                except (ValueError, KeyError) as error:
                    self._publish(execution, self._error(error), "failed", started)
                else:
                    if call.arguments["action"] == "ask":
                        self._has_decisions = True
                        with self._publish_lock:
                            # An HTTP answer can win immediately after tool
                            # registration. Publish the initial pending receipt
                            # only while still live; poll the committed answer.
                            card = self.integration.publish_running_notice(
                                execution["execution_id"], result=value,
                            )
                            if card is not None:
                                self._publish_card(card)
                            self.changed.set()
                    else:
                        self._publish(execution, value, "completed", started)
                return execution["execution_id"]
            owner_type = (_ShellExecution if _is_foreground_shell_run(definition.name, original["arguments"])
                          else _ToolExecution)
            owner = owner_type(
                self.cancel_event, self.changed, self._publish_recovered_handoff,
                name=definition.name, permission=definition.permission, transform=transform,
            )
            owner.root_task_id = (context.get("shell_ownership") or {}).get("root_task_id", "")
            thread = threading.Thread(
                target=self._execute, daemon=True, name=f"card-tool-{execution['execution_id']}",
                args=(execution, definition, original, dict(context), timeout, transform, owner),
            )
            with self._publish_lock:
                self._executions[execution["execution_id"]] = owner
            try:
                thread.start()
            except BaseException as error:
                owner._settle(None, error)
                with self._publish_lock:
                    self._executions.pop(execution["execution_id"])
                self._publish(execution, self._error(error), "failed", time.monotonic())
                raise
        return execution["execution_id"]

    def record(self, call, value: Any, *, status: str) -> None:
        """Persist a known deduplicated outcome, never fake real execution."""
        original = {"name": call.name, "arguments": copy.deepcopy(call.arguments)}
        for field in ("arguments_raw", "parse_error"):
            if getattr(call, field, None) is not None:
                original[field] = copy.deepcopy(getattr(call, field))
        execution, created = self.integration.register_tool(
            call.call_id, original, synthetic=True,
        )
        if created:
            self._publish(execution, value, status, time.monotonic())

    @staticmethod
    def _error(error: BaseException) -> dict[str, Any]:
        if isinstance(error, ToolCancelledError):
            return error.result_payload()
        detail: dict[str, Any] = {
            "exception_type": str(getattr(error, "remote_exception_type", "") or type(error).__name__),
            "message": diagnostic_text(str(error)),
        }
        for field in ("category", "retryable", "retry_after_ms", "still_running",
                      "status_code", "attempt_count", "retry_budget_exhausted"):
            value = getattr(error, field, None)
            if isinstance(value, (bool, int, float)) or (
                isinstance(value, str) and value.strip()
            ):
                detail[field] = value
        error_payload = getattr(error, "error_payload", None)
        if callable(error_payload):
            try:
                reported = error_payload()
            except Exception:
                reported = None
            if isinstance(reported, dict):
                detail.update(reported)
        return {"ok": False, "error": detail}

    @staticmethod
    def _status(value: Any) -> str:
        return "completed" if isinstance(value, dict) and value.get("ok") is True else "failed"

    def _publish(self, execution, value, status, started, *, live=False):
        with self._publish_lock:
            try:
                card = self.integration.tool_result(
                    execution["execution_id"], value, status=status,
                    duration_ms=round((time.monotonic() - started) * 1000), execution_live=live,
                )
                self._publish_card(card)
            except BaseException as error:
                # Surface DB failure; never retry an already-executed tool.
                self._events.put(error)
            self.changed.set()

    def _publish_card(self, card):
        payload = card.raw_payload
        original = payload["original_call"]
        if original["name"] == "user_decision":
            self._decision_sequences.add(card.seq)
        self._events.put(RunEvent(
            type="tool_call_result", tool_call_id=card.tool_call_id or "",
            tool_name=original["name"], arguments=original["arguments"],
            result=payload["result"],
            metadata={"execution_id": payload["execution_id"],
                      "status": payload["execution"]["status"],
                      "elapsed_ms": payload["execution"].get("duration_ms", 0),
                      "execution_live": payload["execution"]["execution_live"],
                      "card_seq": card.seq, "original_call": original},
        ))

    def restore_decisions(self) -> None:
        self._has_decisions = True

    def cancel_decisions(self) -> None:
        from run.tools.user_decisions import DecisionStore

        with self._decision_lock:
            if self._has_decisions:
                DecisionStore(self.integration.store).cancel_integration(self.integration)
                self.changed.set()

    def poll_decisions(self, *, cancel=False) -> bool:
        if cancel:
            self.cancel_decisions()
        if not self._has_decisions:
            return False
        from run.tools.user_decisions import DecisionStore
        decisions = DecisionStore(self.integration.store)
        if not cancel:
            decisions.refresh(self.integration.source, self.integration.session_id,
                              integration_id=self.integration.id)
        cards = decisions.result_cards(self.integration)
        with self._publish_lock:
            for card in cards:
                if card.seq not in self._decision_sequences:
                    self._publish_card(card)
                    self.changed.set()
        return self.has_events()

    def waiting_for_decision(self) -> bool:
        if not self._has_decisions:
            return False
        from run.tools.user_decisions import DecisionStore
        return any(item["mode"] == "wait" for item in DecisionStore(
            self.integration.store,
        ).list(self.integration.source, self.integration.session_id,
               integration_id=self.integration.id))

    def handoff(self, execution_ids: list[str], *, grace_seconds: float = .15) -> None:
        """Wait briefly for fast calls; persist a live receipt before moving on."""
        deadline = time.monotonic() + max(0.0, grace_seconds)
        while True:
            missing = self.integration.missing_receipts(execution_ids)
            if not missing:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self.cancel_event.is_set():
                break
            self.changed.wait(min(.025, remaining))
            self.changed.clear()
        for execution_id in self.integration.missing_receipts(execution_ids):
            with self._publish_lock:
                card = self.integration.publish_running_notice(execution_id)
                if card is not None:
                    self._publish_card(card)
        self.changed.set()

    def wait_for_initial_result(self, execution_id: str, *, timeout: float) -> str:
        """Wait for one short coordination tool without blocking other tools."""
        deadline = time.monotonic() + max(0.0, timeout) + 1.0
        while True:
            status = self.integration.tool_execution_status(execution_id)
            if status is None:
                raise RuntimeError("Tool execution disappeared before its initial result")
            if status != "running":
                return status
            if self.cancel_event.is_set():
                return status
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Tool execution did not publish its initial result")
            self.changed.wait(min(.05, remaining))
            self.changed.clear()

    def _execute(self, execution, definition, original, context, timeout, transform, owner):
        started = time.monotonic()
        def finish_value(value):
            if transform is not None:
                try:
                    value = transform(value)
                except Exception as error:
                    value = {**self._error(error), "execution_completed": True,
                             "unprocessed_result": value}
            payload = tool_result_payload(
                original["name"], value, root=self.integration.store.root,
                user=self.integration.store.user, session_id=self.integration.session_id,
                definition=definition,
            )
            self._publish(execution, payload, self._status(payload), started)

        def invoke():
            return execute_tool(
                definition, original["arguments"], context=context, timeout=timeout,
                cancel_event=owner, preserve_result=True, execution_owner=owner,
            )

        try:
            # The existing thread runs the entire isolated call, including its
            # receive loop, cleanup and any handed-off terminal record.
            value = owner.drive(invoke)
        except BaseException as error:
            if owner._has_handoff_job():
                logging.getLogger(__name__).exception("工具移交作业收尾失败：%s", execution["execution_id"])
                return
            if isinstance(error, HOST_CONTROL_EXCEPTIONS):
                self._publish(execution, self._error(error), "failed", started)
                with self._publish_lock:
                    self._events.put(error)
                    self.changed.set()
                return
            completion = getattr(error, "completion_future", None)
            if completion is not None:
                # Persist the watchdog fact first, then attach the real result.
                # add_done_callback is also safe if exit raced with the timeout.
                status = "cancelling" if isinstance(error, ToolCancelledError) else "timed_out_running"
                self._publish(execution, self._error(error), status, started, live=True)

                def exited(future, error_snapshot=error):
                    if isinstance(error_snapshot, ToolCancelledError):
                        value = error_snapshot.result_payload()
                        value["error"]["still_running"] = False
                        self._publish(execution, value, "cancelled", started)
                        return
                    try:
                        value = future.result()
                    except BaseException as late_error:
                        self._publish(execution, self._error(late_error), "failed", started)
                    else:
                        finish_value(value)

                completion.add_done_callback(exited)
            else:
                live = isinstance(error, (ToolCancelledError, ToolTimeoutError)) and error.still_running
                if isinstance(error, ToolCancelledError):
                    status = "stop_exit_unconfirmed" if live else "cancelled"
                elif isinstance(error, ToolTimeoutError):
                    status = "timed_out_running" if live else "timed_out"
                else:
                    status = "failed"
                self._publish(execution, self._error(error), status, started, live=live)
        else:
            if not owner._has_handoff_job():
                finish_value(value)
        finally:
            with self._publish_lock:
                self._executions.pop(execution["execution_id"])

    def events(self) -> list[RunEvent]:
        with self._publish_lock:
            self.changed.clear()
            result = []
            while True:
                try:
                    value = self._events.get_nowait()
                except queue.Empty:
                    return result
                if isinstance(value, BaseException):
                    raise value
                result.append(value)

    def has_events(self) -> bool:
        with self._publish_lock:
            return not self._events.empty()

    def wait(self, seconds: float = .1) -> None:
        self.changed.wait(seconds)

    def drain_stop(self, *, deadline: float | None = None) -> list[RunEvent]:
        """Wait for cancellation receipts without letting a stuck tool block forever."""
        if deadline is None:
            deadline = time.monotonic() + STOP_CLEANUP_SECONDS
        while any(row["status"] not in {"cancelling", "stop_exit_unconfirmed"}
                  for row in self.integration.live_executions()):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.changed.wait(min(.1, remaining))
            self.changed.clear()
        return self.events()
