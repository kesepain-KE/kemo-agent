"""Thread-safe handoff for guidance submitted while a run is active."""

from __future__ import annotations

from contextlib import contextmanager
import itertools
import queue
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast


GuidanceMode = Literal["interrupt", "background"]
HandoffAction = Literal["background", "stop", "wait"]

# Ordering stamps must survive coarse platform clocks. Windows CPython before
# 3.13 reads time.monotonic() from GetTickCount64 with a 15.6 ms tick, so a
# tool dispatch and a guidance offer that really happened in that order can
# return the same value and lose their order. A counter has no granularity.
_ORDER = itertools.count(1)


def next_order() -> int:
    """Allocate a monotonically increasing stamp that never collapses."""
    return next(_ORDER)


@dataclass(slots=True)
class GuidanceInput:
    """A structured message submitted while a run is active.

    ``uploaded_files`` contains only server-issued upload descriptors.  The
    web boundary validates those descriptors before they reach this mailbox;
    the runtime still revalidates them before exposing them to a provider or
    tool.  Keeping the text optional is intentional: an attachment-only
    guidance is a valid user message.
    """

    id: str = ""
    text: str = ""
    uploaded_files: list[dict[str, Any]] = field(default_factory=list)
    mode: GuidanceMode = "interrupt"
    _offered_at: float = field(default=0.0, compare=False, repr=False)
    _offer_order: int = field(default=0, compare=False, repr=False)

    @property
    def display_text(self) -> str:
        text = self.text.strip()
        if text:
            return text
        names = [
            str(item.get("name") or "附件")
            for item in self.uploaded_files
            if isinstance(item, dict)
        ]
        return "附件引导：" + "、".join(names or ["新增输入资产"])

    def history_detail(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text.strip(),
            "display_text": self.display_text,
            "uploaded_files": [dict(item) for item in self.uploaded_files],
        }


def normalize_guidance(value: Any) -> GuidanceInput | None:
    """Normalize new envelopes while preserving the legacy string queue API."""

    if isinstance(value, GuidanceInput):
        if not value.text.strip() and not value.uploaded_files:
            return None
        return value
    if isinstance(value, str) and value.strip():
        return GuidanceInput(text=value.strip())
    if isinstance(value, dict):
        text = value.get("text", value.get("guidance", ""))
        files = value.get("uploaded_files", [])
        mode = value.get("mode", "interrupt")
        if mode not in ("interrupt", "background"):
            mode = "interrupt"
        if not isinstance(text, str):
            text = str(text or "")
        if not isinstance(files, list):
            files = []
        normalized_files = [dict(item) for item in files if isinstance(item, dict)]
        if not text.strip() and not normalized_files:
            return None
        return GuidanceInput(
            id=str(value.get("id", value.get("guidance_id", "")) or "").strip(),
            text=text.strip(),
            uploaded_files=normalized_files,
            mode=mode,
        )
    return None


def drain(channel, *, closing=False) -> list:
    method = getattr(channel, "drain_or_close" if closing else "drain", None)
    if callable(method):
        return cast(list, method())
    values = []
    while channel is not None:
        try:
            values.append(channel.get_nowait())
        except queue.Empty:
            break
    return values


class QueuedGuidance:
    """Delivery boundary for queue-compatible sources without GuidanceMailbox.offer."""

    def __init__(self, channel):
        self.channel = channel
        self._lock = threading.Lock()
        self._received = 0

    def drain(self, *, closing=False):
        with self._lock:
            values = [item for raw in drain(self.channel, closing=closing)
                      if (item := normalize_guidance(raw)) is not None]
            self._received += len(values)
            return values

    def drain_or_close(self):
        return self.drain(closing=True)

    @contextmanager
    def guard_delivery(self, delivered):
        # Do not race a drain between the queue check and counting the removed inputs.
        with self._lock:
            yield self._received == delivered and (self.channel is None or not self.channel.qsize())


class GuidanceMailbox:
    """Atomically assign guidance to the current run or the next turn."""

    def __init__(self, maxsize: int = 8) -> None:
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=max(1, int(maxsize)))
        self._lock = threading.Lock()
        self._open = True
        self._accepted = 0
        self._handoff_choices: dict[tuple[str, str], tuple[HandoffAction, ...]] = {}
        self._handoff_answers: dict[tuple[str, str], HandoffAction] = {}

    def request_handoff_choice(self, guidance_id: str, execution_id: str,
                               actions: tuple[HandoffAction, ...]) -> bool:
        with self._lock:
            if not self._open:
                return False
            self._handoff_choices[guidance_id, execution_id] = actions
            return True

    def choose_handoff(self, guidance_id: str, execution_id: str, action: HandoffAction) -> bool:
        with self._lock:
            key = (guidance_id, execution_id)
            if action not in self._handoff_choices.get(key, ()) or key in self._handoff_answers:
                return False
            self._handoff_answers[key] = action
            return True

    def take_handoff_choice(self, guidance_id: str, execution_id: str) -> HandoffAction | None:
        with self._lock:
            key = (guidance_id, execution_id)
            action = self._handoff_answers.pop(key, None)
            if action is not None:
                self._handoff_choices.pop(key, None)
            return action

    def close_handoff_choice(self, guidance_id: str, execution_id: str) -> None:
        with self._lock:
            key = (guidance_id, execution_id)
            self._handoff_choices.pop(key, None)
            self._handoff_answers.pop(key, None)

    def offer(self, value: str | GuidanceInput | dict[str, Any]) -> tuple[bool, int]:
        """Return ``(accepted_by_current_run, queue_size)``."""

        normalized = normalize_guidance(value)
        if normalized is None:
            raise ValueError("引导必须包含文本或至少一个附件")
        with self._lock:
            if not self._open:
                return False, 0
            # Keep bare strings as strings for compatibility with custom event
            # sources and third-party integrations that consume this mailbox.
            if not isinstance(value, str):
                value = replace(normalized, _offered_at=time.monotonic(), _offer_order=next_order())
            self._queue.put_nowait(value)
            self._accepted += 1
            return True, self._queue.qsize()

    @contextmanager
    def guard_delivery(self, delivered: int):
        """Serialize a short commit with offers, including dequeued but undelivered inputs."""
        with self._lock:
            yield self._accepted == delivered

    def drain(self) -> list[Any]:
        """Drain at a normal tool boundary without closing input."""

        with self._lock:
            return self._drain_unlocked()

    def drain_or_close(self) -> list[Any]:
        """Drain pending values, or atomically close when none remain."""

        with self._lock:
            values = self._drain_unlocked()
            if not values:
                self._close_unlocked()
            return values

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()

    def close_and_drain(self) -> list[Any]:
        """Atomically stop offers and return values needing a final disposition."""

        with self._lock:
            self._close_unlocked()
            return self._drain_unlocked()

    def _close_unlocked(self) -> None:
        self._open = False
        self._handoff_choices.clear()
        self._handoff_answers.clear()

    @property
    def accepting(self) -> bool:
        with self._lock:
            return self._open

    def qsize(self) -> int:
        with self._lock:
            return self._queue.qsize() + len(self._handoff_answers)

    def get(self, block: bool = True, timeout: float | None = None) -> Any:
        """Queue-compatible accessor for custom event sources and tests."""

        return self._queue.get(block=block, timeout=timeout)

    def get_nowait(self) -> Any:
        return self._queue.get_nowait()

    def _drain_unlocked(self) -> list[Any]:
        values: list[Any] = []
        while True:
            try:
                value = self._queue.get_nowait()
            except queue.Empty:
                return values
            normalized = normalize_guidance(value)
            if normalized is not None:
                values.append(value.strip() if isinstance(value, str) else normalized)
