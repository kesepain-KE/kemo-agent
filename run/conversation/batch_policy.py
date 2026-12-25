"""Pure pre-dispatch rules. The caller owns ordering, recording and counters."""
from __future__ import annotations

from collections.abc import Mapping, Sequence, Set
from typing import Any

from run.retry import attempt_dedup_policy


_BATCH_COUPLED_TOOLS = frozenset({
    "todo", "task_time", "subagent_dispatch", "user_decision", "attach_media",
    "wait_for_condition",
})
_READ_ONLY_ACTION_TOOLS = frozenset({"file", "memory_manage"})


def is_independent_read_only_call(
    call: Any,
    registry_tools: Mapping[str, Any],
) -> bool:
    """Return True only when this call is provably side-effect-free and uncoupled."""
    name = str(getattr(call, "name", "") or "").strip()
    if name in _BATCH_COUPLED_TOOLS:
        return False
    definition = registry_tools.get(name)
    if definition is None or not getattr(definition, "enabled", True):
        return False
    if getattr(definition, "permission", None) == "read":
        return True
    if getattr(call, "parse_error", None) is not None:
        return False
    arguments = getattr(call, "arguments", None)
    if not isinstance(arguments, Mapping):
        return False
    action = arguments.get("action")
    if name in _READ_ONLY_ACTION_TOOLS:
        return (
            isinstance(action, str)
            and action == action.strip().lower()
            and attempt_dedup_policy(name, {"action": action}) == "reexecute"
        )
    return False


def batch_can_admit_independently(
    calls: Sequence[Any],
    registry_tools: Mapping[str, Any],
) -> bool:
    """Allow per-item admission only when every call in the batch is independent and read-only."""
    return bool(calls) and all(
        is_independent_read_only_call(call, registry_tools) for call in calls
    )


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
