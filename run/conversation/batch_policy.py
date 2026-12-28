"""Pure pre-dispatch rules. The caller owns ordering, recording and counters."""
from __future__ import annotations

from collections.abc import Mapping, Sequence, Set
from typing import Any


def _annotation(definition: Any, name: str, default: Any = None) -> Any:
    annotations = getattr(definition, "annotations", None)
    if annotations is None:
        return default
    value = annotations.get(name, default) if hasattr(annotations, "get") else getattr(annotations, name, default)
    return value if isinstance(value, type(default)) or default is None else default


def is_independent_read_only_call(
    call: Any,
    registry_tools: Mapping[str, Any],
) -> bool:
    """Return True only when this call is provably side-effect-free and uncoupled."""
    name = str(getattr(call, "name", "") or "").strip()
    definition = registry_tools.get(name)
    if definition is None or not getattr(definition, "enabled", True):
        return False
    if getattr(definition, "legacy", False) or not getattr(definition, "operation", ""):
        from run.tools.legacy import legacy_is_independent_read_only_call

        return legacy_is_independent_read_only_call(call, definition)
    if getattr(call, "parse_error", None) is not None:
        return False
    annotations = getattr(definition, "annotations", None)
    if annotations is None:
        return getattr(definition, "permission", None) == "read"
    read_only = bool(getattr(annotations, "read_only", False))
    independent = bool(getattr(annotations, "independent", False))
    coupled = bool(getattr(annotations, "batch_coupled", False))
    if getattr(definition, "operation", ""):
        return read_only and independent and not coupled
    # Dynamically installed single-tool plugins keep their permission-based rule.
    return (getattr(definition, "permission", None) == "read") or (
        read_only and independent and not coupled
    )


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
    definition: Any = None,
    batch_size: int,
    todo_changed: bool,
    batch_time_writes: Set[str],
    time_plan_calls: Mapping[str, str],
    ready_time_writes: Set[str],
) -> tuple[bool, dict[str, str] | None]:
    """Return the next Todo slot state and an optional not-executed error."""
    new_contract = bool(
        definition is not None
        and getattr(definition, "operation", "")
        and not getattr(definition, "legacy", False)
    )
    family = _annotation(definition, "todo_batch_family", "") if new_contract else (
        "todo" if name == "todo" else ""
    )
    if family == "todo" and action in {"create", "apply", "end"}:
        if todo_changed or (action == "end" and batch_size != 1):
            return todo_changed, {
                "code": "todo_batch_limit",
                "message": "每次响应最多执行一次 Todo 写入（create、apply 或 end）；Todo end 必须单独调用",
            }
        return True, None
    write = _annotation(definition, "time_plan_write", "") if new_contract else (
        action if name == "task_time" and isinstance(action, str) else ""
    )
    if not isinstance(write, str) or not write:
        if name == "task_time" and isinstance(action, str):
            write = action
    if write and (
        write in batch_time_writes
        or (write in time_plan_calls and write not in ready_time_writes)
    ):
        return todo_changed, {
            "code": "time_plan_required",
            "message": "未取得本轮 time_plan 的有效草案，本次未写入。"
                       "等框架交付结果后再生成写入调用；失败或跳过时不要猜测时间。",
        }
    return todo_changed, None
