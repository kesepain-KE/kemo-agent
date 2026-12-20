"""Bounded replay for an existing Run; reconnecting never starts execution."""
from __future__ import annotations

from collections import deque
from itertools import islice
import copy
import json
import threading
import time

from events import RunEvent
from run.tools import stop_snapshot_arguments


def _event_bytes(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


class RunEventJournal:
    def __init__(self, *, max_bytes=2 * 1024 * 1024, snapshot_bytes=4 * 1024 * 1024):
        self.max_bytes = max_bytes
        self.snapshot_bytes = snapshot_bytes
        self.condition = threading.Condition()
        self.events = deque()
        self.bytes = 0
        self.cursor = 0
        self.history_seq = 0
        self.snapshot_events = []
        self.context_window = None
        self.handoff_choices = {}
        self.snapshot_size = 0
        self.snapshot_incomplete = False
        self.closed = False
        self.terminal = None
        self.finished_at = 0.0

    def publish(self, event: RunEvent, *, history_seq=0) -> RunEvent:
        with self.condition:
            self.cursor += 1
            event.metadata = {**event.metadata, "web_event_seq": self.cursor}
            value = event.to_dict()
            # Detailed request fingerprints stay in durable diagnostics, not
            # in the reconnect buffer or its lightweight terminal snapshot.
            if "provider_request_diagnostics" in value.get("metadata", {}):
                value = {**value, "metadata": {
                    key: data for key, data in value["metadata"].items()
                    if key != "provider_request_diagnostics"
                }}
            size = _event_bytes(value)
            self.events.append((self.cursor, value, size))
            self.bytes += size
            while self.events and (self.bytes > self.max_bytes or len(self.events) > 2048):
                self.bytes -= self.events.popleft()[2]

            if history_seq > self.history_seq:
                self.history_seq = history_seq
                self.snapshot_events = []
                self.snapshot_size = 0
                self.snapshot_incomplete = False
            # Tool cards are already durable before their events are published.
            # The snapshot only adds progress since the durable card watermark.
            durable_tool = history_seq and event.type in {"tool_call_start", "tool_call_result"}
            if event.type == "context_window":
                # The latest window is live state, independent of the history watermark.
                self.context_window = value
            elif event.type == "guidance_handoff":
                # Confirmation is live control state, not a history delta.
                # Saving another tool's result must not erase this choice.
                execution_id = event.metadata.get("execution_id")
                if execution_id and event.metadata.get("status") == "awaiting_confirmation":
                    self.handoff_choices[execution_id] = value
                else:
                    self.handoff_choices.pop(execution_id, None)
            elif not durable_tool and event.type not in {"done", "error"}:
                last = self.snapshot_events[-1] if self.snapshot_events else None
                if (last and event.type in {"text_delta", "reasoning_delta"}
                        and all(last.get(key) == value.get(key)
                                for key in ("type", "item_id", "response_id", "content_index", "request_id"))
                        and (event.type != "reasoning_delta"
                             or last.get("protocol_event_type") == value.get("protocol_event_type"))):
                    self.snapshot_size += (
                        _event_bytes(event.content) - 2
                        + _event_bytes(value.get("metadata", {})) - _event_bytes(last.get("metadata", {}))
                    )
                    last["content"] = last.get("content", "") + event.content
                    last["metadata"] = value.get("metadata", {})
                else:
                    self.snapshot_events.append(copy.deepcopy(value))
                    self.snapshot_size += size
                while self.snapshot_events and self.snapshot_size > self.snapshot_bytes:
                    removed = self.snapshot_events.pop(0)
                    self.snapshot_size -= _event_bytes(removed)
                    self.snapshot_incomplete = True
            if event.type == "tool_call_result" and not event.metadata.get("execution_live"):
                self.handoff_choices.pop(event.metadata.get("execution_id"), None)
            if event.type in {"done", "error"} and not (
                event.metadata.get("retryable") and event.metadata.get("committed") is False
            ):
                self.closed = True
                self.context_window = None
                self.handoff_choices.clear()
                self.terminal = {**value, "metadata": {
                    key: data for key, data in value.get("metadata", {}).items()
                    if key in {"run_id", "integration_id", "source", "session_id", "user", "status", "cancelled",
                               "committed", "stop_reason", "requested_stop_reason", "task_plan_id", "web_event_seq", "failure"}
                }}
                self.finished_at = time.monotonic()
            self.condition.notify_all()
            return event

    def finish(self):
        with self.condition:
            if not self.closed:
                self.publish(RunEvent(type="error", error={
                    "code": "RUN_MISSING_TERMINAL", "message": "运行结束但未返回终态，请核对已保存记录",
                }, metadata={"status": "failed", "committed": False}))
            self.condition.notify_all()

    def snapshot(self):
        with self.condition:
            windows = [self.context_window] if self.context_window is not None else []
            return {
                "cursor": self.cursor, "history_seq": self.history_seq,
                "events": copy.deepcopy(sorted(
                    [*self.snapshot_events, *windows, *self.handoff_choices.values()],
                    key=lambda value: value["metadata"]["web_event_seq"],
                )),
                "snapshot_incomplete": self.snapshot_incomplete, "finished": self.closed,
                "terminal": copy.deepcopy(self.terminal),
            }

    def read(self, after, *, history_seq, wait=5):
        with self.condition:
            if after >= self.cursor and not self.closed:
                self.condition.wait_for(
                    lambda: self.cursor > after or self.closed, timeout=min(5, max(0, wait)),
                )
            first = self.events[0][0] if self.events else self.cursor + 1
            if after > self.cursor or after < first - 1 or history_seq == 0 and self.history_seq > 0:
                return {"reset": True, "snapshot": self.snapshot()}
            pending = (value for seq, value, _ in self.events if seq > after)
            events = [copy.deepcopy(value) for value in islice(pending, 256)]
            cursor = events[-1]["metadata"]["web_event_seq"] if events else after
            return {"reset": False, "events": events,
                    "finished": self.closed and cursor >= self.cursor, "cursor": cursor}


def publish_run_event(service, active, event):
    event = copy.copy(event)
    event.metadata = {**dict(event.metadata or {}), "user": active.user, "source": active.source,
                      "session_id": active.session_id, "run_id": active.run_id}
    if event.type in {"tool_call_start", "tool_call_result"}:
        event.arguments = stop_snapshot_arguments(event.arguments)
        if isinstance(original := event.metadata.get("original_call"), dict):
            event.metadata["original_call"] = stop_snapshot_arguments(original)
    history_seq = 0
    if event.type == "context_window":
        history_seq = int((event.metadata.get("context_snapshot") or {}).get("last_seq") or 0)
    elif event.type in {"tool_call_start", "tool_call_result", "done", "error"}:
        from run.cards import CardStore, card_read_connection, session_key
        if CardStore(service.root, active.user).path.is_file():
            with card_read_connection(service.root, active.user) as db:
                row = db.execute("SELECT last_seq FROM card_sessions WHERE session_key=?",
                                 (session_key(active.source, active.session_id),)).fetchone() if db else None
                history_seq = row["last_seq"] if row else 0
    if event.type in {"context_window", "done", "error"}:
        key = (active.user, active.source, active.session_id)
        service._overview_cache.invalidate(lambda candidate: candidate == key)
    return active.journal.publish(event, history_seq=history_seq)


def retire_run(service, active):
    active.journal.finish()
    with service._active_runs_lock:
        active.guidance.close()
        service._active_runs.pop(active.run_id, None)
        service._finished_runs[active.run_id] = active
        now = time.monotonic()
        total = sum(run.journal.bytes + run.journal.snapshot_size
                    for run in service._finished_runs.values())
        for key, run in list(service._finished_runs.items()):
            weight = run.journal.bytes + run.journal.snapshot_size
            if (now - run.journal.finished_at > 120 or len(service._finished_runs) > 16
                    or total > 16 * 1024 * 1024):
                service._finished_runs.pop(key)
                total -= weight
