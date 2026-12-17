"""Validate tool inputs and compute watchdog budgets without starting workers."""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from plugins.manifest import TOOL_TIMEOUT_POLICIES
from run.tools.errors import ToolValidationError

if TYPE_CHECKING:
    from run.tools.registry import ToolDefinition


_AGENT_TOOL_WATCHDOG_GRACE = 5.0


def validate_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    if not isinstance(arguments, dict):
        raise ToolValidationError("工具参数必须是 JSON 对象")
    properties = schema.get("properties") or {}
    required = schema.get("required") or []
    missing = [name for name in required if name not in arguments]
    if missing:
        raise ToolValidationError(f"缺少必填参数：{', '.join(missing)}")
    if schema.get("additionalProperties") is False:
        extras = [name for name in arguments if name not in properties]
        if extras:
            raise ToolValidationError(f"未知参数：{', '.join(extras)}")
    for name, value in arguments.items():
        rule = properties.get(name)
        if not isinstance(rule, dict):
            continue
        expected = rule.get("type")
        matches = {
            "string": isinstance(value, str),
            "integer": isinstance(value, int) and not isinstance(value, bool),
            "number": isinstance(value, (int, float)) and not isinstance(value, bool),
            "boolean": isinstance(value, bool),
            "object": isinstance(value, dict),
            "array": isinstance(value, list),
            "null": value is None,
        }.get(str(expected), True)
        if not matches:
            raise ToolValidationError(f"参数 {name} 类型应为 {expected}", field=name, kind="type")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in rule and value < rule["minimum"]:
                raise ToolValidationError(f"参数 {name} 小于最小值 {rule['minimum']}", field=name, kind="minimum")
            if "maximum" in rule and value > rule["maximum"]:
                raise ToolValidationError(f"参数 {name} 大于最大值 {rule['maximum']}", field=name, kind="maximum")


def _positive_timeout(value: Any, *, field: str) -> float:
    if isinstance(value, bool):
        raise ToolValidationError(f"{field} 必须是正数")
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise ToolValidationError(f"{field} 必须是正数") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ToolValidationError(f"{field} 必须是正数")
    return timeout


DEFAULT_QUERY_WAIT_SECONDS = 30


def query_wait_seconds(timeout: Any, *, action: str = "status") -> int:
    if type(timeout) is not int or not 1 <= timeout <= 60:
        raise ValueError(f"{action} 等待的 timeout 必须是 1..60 秒的整数")
    return timeout


def shell_status_wait_seconds(timeout: int | None) -> int:
    return query_wait_seconds(DEFAULT_QUERY_WAIT_SECONDS if timeout is None else timeout)


def resolve_tool_timeout(
    tool: ToolDefinition,
    arguments: dict[str, Any],
    *,
    default_timeout: float,
    context: dict[str, Any] | None = None,
) -> float:
    """Resolve one tool watchdog deadline from its declared runtime policy."""

    default = _positive_timeout(default_timeout, field="tools.timeout")
    if tool.timeout_policy not in TOOL_TIMEOUT_POLICIES:
        raise ToolValidationError(
            f"工具 {tool.name} timeout_policy 无效：{tool.timeout_policy}"
        )
    action = arguments.get("action")
    if arguments.get("wait") is True and (
        (tool.name in {"shell", "subagent_dispatch"} and action == "status")
        or (tool.name == "shell" and action == "read")
        or (tool.name == "user_decision" and action == "get")
    ):
        try:
            wait_seconds = query_wait_seconds(arguments.get("timeout", DEFAULT_QUERY_WAIT_SECONDS), action=action)
        except ValueError as exc:
            raise ToolValidationError(str(exc)) from exc
        # 预留执行启动、最后一次查状态和回传的时间，不延长查询本身的等待。
        return wait_seconds + 5.0
    if tool.name == "shell" and action in (None, "run") and arguments.get("background") is True:
        from run.tools.shell_policy import SHELL_DEFAULT_CAP
        requested = arguments.get("timeout")
        if (arguments.get("lifetime") == "independent" or arguments.get("no_timeout") is True
                or type(requested) is int and requested > SHELL_DEFAULT_CAP):
            # This watchdog owns submission, not the job's (possibly open-ended) execution budget.
            return 10.0
    # user_decision 的 timeout 只属于上面的等待查询，其他操作仍用原默认期限。
    if tool.timeout_policy == "submission" or tool.name == "user_decision":
        return default
    properties = tool.input_schema.get("properties") or {}
    timeout_rule = properties.get("timeout")
    if tool.timeout_policy == "agent_runtime":
        # A caller-provided subagent timeout is the deadline for this tool as
        # well.  Otherwise the process/thread watchdog can expire first and
        # hide the task id that lets the caller inspect or cancel a still-
        # running subagent.
        if "timeout" in arguments and isinstance(timeout_rule, dict):
            requested = _positive_timeout(arguments["timeout"], field="参数 timeout")
            grace = float(tool.timeout_grace_seconds)
            if not math.isfinite(grace) or grace < 0 or grace > 30:
                raise ToolValidationError(
                    f"工具 {tool.name} timeout_grace_seconds 必须是 0..30 秒之间"
                )
            return requested + grace
        runtime_timeout = (context or {}).get("agent_timeout", default)
        return _positive_timeout(
            runtime_timeout,
            field="agent_runtime.default_timeout",
        ) + _AGENT_TOOL_WATCHDOG_GRACE

    if "timeout" in arguments and isinstance(timeout_rule, dict):
        requested = _positive_timeout(arguments["timeout"], field="参数 timeout")
        grace = float(tool.timeout_grace_seconds)
        if not math.isfinite(grace) or grace < 0 or grace > 30:
            raise ToolValidationError(
                f"工具 {tool.name} timeout_grace_seconds 必须在 0..30 秒之间"
            )
        return requested + grace
    return default
