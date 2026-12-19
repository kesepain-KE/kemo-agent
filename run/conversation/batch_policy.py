"""Pure pre-dispatch rules. The caller owns ordering, recording and counters."""
from __future__ import annotations

from collections.abc import Mapping, Set
from typing import Any


def batch_admission(
    name: str,
    action: Any,
    *,
    batch_size: int,
    todo_changed: bool,
    batch_time_writes: Set[str],
    time_plan_calls: Mapping[str, str],
    ready_time_writes: Set[str],
) -> tuple[bool, dict[str, str] | None]:
    """Return the next Todo slot state and an optional not-executed error."""
    if name == "todo" and action in {"create", "apply", "end"}:
        if todo_changed or (action == "end" and batch_size != 1):
            return todo_changed, {
                "code": "todo_batch_limit",
                "message": "每次响应最多执行一次 Todo 写入（create、apply 或 end）；Todo end 必须单独调用",
            }
        return True, None
    if name == "task_time" and isinstance(action, str) and (
        action in batch_time_writes or (action in time_plan_calls and action not in ready_time_writes)
    ):
        return todo_changed, {
            "code": "time_plan_required",
            "message": "未取得本轮 time_plan 的有效草案，本次未写入。"
                       "等框架交付结果后再生成写入调用；失败或跳过时不要猜测时间。",
        }
    return todo_changed, None
