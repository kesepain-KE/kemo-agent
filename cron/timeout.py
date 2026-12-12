"""Cron 单次尝试的超时与停止信号。"""

from __future__ import annotations

import math
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from run.config import DEFAULT_AGENT_TIMEOUT_SECONDS
from run.scheduler import CronValidationError


def cron_task_timeout(
    task: dict[str, Any], config: dict[str, Any], *, default_timeout: float = DEFAULT_AGENT_TIMEOUT_SECONDS,
) -> float | None:
    if task.get("no_timeout") is True:
        return None
    if (timeout := task.get("timeout")) is not None:
        return float(timeout)
    value = (config.get("agent_runtime") or {}).get("default_timeout", default_timeout)
    if type(value) not in (int, float) or value <= 0 or not math.isfinite(value):
        raise CronValidationError("agent_runtime.default_timeout 必须是正有限秒数")
    return float(value)


@contextmanager
def cron_cancellation(
    parent: threading.Event | None, timeout: float | None, *,
    manual_cancel: threading.Event, on_timeout: Callable[[], None] | None = None,
) -> Iterator[threading.Event]:
    cancel = threading.Event()
    finished = threading.Event()
    lock = threading.Lock()
    deadline = None if timeout is None else time.monotonic() + timeout

    def request_stop(now: float, *, finishing: bool = False) -> None:
        with lock:
            if finished.is_set():
                return
            if finishing:
                finished.set()
            if cancel.is_set():
                return
            if manual_cancel.is_set():
                reason = "cancelled"
            elif parent is not None and parent.is_set():
                reason = getattr(parent, "stop_reason", "cancelled")
            elif deadline is not None and now >= deadline:
                reason = "timeout"
            else:
                return
            setattr(cancel, "stop_reason", reason)
            cancel.set()
        if reason == "timeout" and on_timeout is not None:
            on_timeout()

    def watch() -> None:
        while not finished.is_set():
            now = time.monotonic()
            request_stop(now)
            if cancel.is_set():
                return
            delay = .05
            if deadline is not None:
                delay = min(delay, max(0., deadline - now))
            if finished.wait(delay):
                return

    monitor = None
    request_stop(time.monotonic())
    if not cancel.is_set():
        monitor = threading.Thread(target=watch, daemon=True, name="cron-deadline")
        monitor.start()
    try:
        yield cancel
    finally:
        request_stop(time.monotonic(), finishing=True)
        if monitor is not None:
            monitor.join()
