"""Validate tool inputs and compute watchdog budgets without starting workers."""
from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from jsonschema import Draft202012Validator

from plugins.manifest import TOOL_TIMEOUT_POLICIES
from run.tools.errors import ToolValidationError

if TYPE_CHECKING:
    from run.tools.registry import ToolDefinition


_AGENT_TOOL_WATCHDOG_GRACE = 5.0


def _child_field(path: str, name: str) -> str:
    if not path:
        return name
    if name.isidentifier():
        return f"{path}.{name}"
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return f'{path}["{escaped}"]'


def _field_path(error: Any) -> str:
    path = error.json_path
    if path == "$":
        return ""
    if path.startswith("$."):
        return path[2:]
    if path.startswith("$["):
        return path[1:]
    return path


def _error_sort_key(error: Any) -> tuple[int, int, tuple[str, ...]]:
    priority = {"required": 0, "additionalProperties": 1, "type": 2}.get(error.validator, 3)
    parts = tuple(str(part) for part in error.absolute_path)
    return priority, len(parts), parts


_SIMPLE_ERRORS: dict[str, tuple[str, str]] = {
    "type": ("type", "参数 {path} 类型应为 {value}"),
    "minimum": ("minimum", "参数 {path} 小于最小值 {value}"),
    "maximum": ("maximum", "参数 {path} 大于最大值 {value}"),
    "exclusiveMinimum": ("minimum", "参数 {path} 必须大于 {value}"),
    "exclusiveMaximum": ("maximum", "参数 {path} 必须小于 {value}"),
    "enum": ("enum", "参数 {path} 不在允许值中"),
    "const": ("const", "参数 {path} 必须等于 {value!r}"),
    "pattern": ("pattern", "参数 {path} 不符合 pattern"),
    "minLength": ("length", "参数 {path} 长度不能小于 {value}"),
    "maxLength": ("length", "参数 {path} 长度不能大于 {value}"),
    "minItems": ("items", "参数 {path} 元素数量不能小于 {value}"),
    "maxItems": ("items", "参数 {path} 元素数量不能大于 {value}"),
    "uniqueItems": ("items", "参数 {path} 元素不得重复"),
}


def _validation_error(error: Any) -> ToolValidationError:
    path = _field_path(error)
    validator = str(error.validator or "")
    if validator in {"oneOf", "anyOf"}:
        return ToolValidationError(
            f"参数 {path or '$'} 必须且只能满足一组互斥条件",
            field=path,
            kind="one_of" if validator == "oneOf" else "any_of",
        )
    if validator == "not":
        rule = error.schema.get("not") if isinstance(error.schema, dict) else None
        forbidden = rule.get("required") if isinstance(rule, dict) else None
        if isinstance(forbidden, list) and isinstance(error.instance, dict):
            present = [str(name) for name in forbidden if name in error.instance]
            if present:
                field = _child_field(path, present[0])
                return ToolValidationError(
                    f"参数 {field} 在当前条件下不允许出现",
                    field=field,
                    kind="forbidden",
                )
        return ToolValidationError(
            f"参数 {path or '$'} 不符合互斥约束",
            field=path,
            kind="forbidden",
        )
    if validator == "required":
        required = error.validator_value if isinstance(error.validator_value, list) else []
        missing = [
            str(name)
            for name in required
            if isinstance(error.instance, dict) and name not in error.instance
        ]
        if not missing:
            missing = [str(error.message)]
        field = _child_field(path, missing[0])
        message = (
            f"参数 {field} 缺少必填字段：{', '.join(missing)}"
            if path
            else f"缺少必填参数：{', '.join(missing)}"
        )
        return ToolValidationError(message, field=field, kind="required")
    if validator == "additionalProperties":
        properties = error.schema.get("properties") if isinstance(error.schema, dict) else {}
        properties = properties if isinstance(properties, dict) else {}
        extras = [
            str(name)
            for name in error.instance
            if isinstance(error.instance, dict) and name not in properties
        ] if isinstance(error.instance, dict) else []
        field = _child_field(path, extras[0]) if extras else path
        message = (
            f"参数 {field} 包含未知参数：{', '.join(extras)}"
            if path
            else f"未知参数：{', '.join(extras)}"
        )
        return ToolValidationError(message, field=field, kind="additional_properties")
    simple = _SIMPLE_ERRORS.get(validator)
    if simple is not None:
        kind, template = simple
        return ToolValidationError(
            template.format(path=path or "$", value=error.validator_value),
            field=path,
            kind=kind,
        )
    return ToolValidationError(
        f"参数 {path or '$'} 不符合 Schema 约束（{validator or 'schema'}）",
        field=path,
        kind=validator or "schema",
    )


def validate_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    if not isinstance(arguments, dict):
        raise ToolValidationError("工具参数必须是 JSON 对象")
    errors = sorted(
        Draft202012Validator(schema).iter_errors(arguments),
        key=_error_sort_key,
    )
    if errors:
        raise _validation_error(errors[0])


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
    if getattr(tool, "legacy", False) or not getattr(tool, "operation", ""):
        return _legacy_tool_timeout(
            tool, arguments, default=default, context=context,
        )
    annotations = getattr(tool, "annotations", None)
    if annotations is not None and getattr(annotations, "wait_query", False):
        action_field = getattr(annotations, "wait_action_field", "")
        action = str(arguments.get(action_field) or "") if action_field else ""
        if arguments.get("wait") is True and (
            not getattr(annotations, "wait_action", "") or action == annotations.wait_action
        ):
            from run.tools.normalize import wait_seconds

            try:
                seconds = wait_seconds(arguments, annotations)
            except ValueError as exc:
                raise ToolValidationError(str(exc)) from exc
            return seconds + 5.0
    if annotations is not None and getattr(annotations, "background_submission", False):
        if arguments.get("background") is True:
            from run.tools.shell_policy import SHELL_DEFAULT_CAP

            requested_ms = arguments.get("timeout_ms")
            if type(requested_ms) is int and requested_ms > SHELL_DEFAULT_CAP * 1000:
                # This watchdog owns submission, not the job's execution budget.
                return 10.0
    if tool.timeout_policy == "submission" or (
        annotations is not None and getattr(annotations, "decision_tool", False)
    ):
        return default
    properties = tool.input_schema.get("properties") or {}
    timeout_field = "timeout_ms" if "timeout_ms" in properties else (
        "timeout" if "timeout" in properties else ""
    )
    if tool.timeout_policy == "agent_runtime":
        if timeout_field and timeout_field in arguments:
            requested = _positive_timeout(
                arguments[timeout_field], field=f"参数 {timeout_field}",
            )
            if timeout_field == "timeout_ms":
                requested /= 1000.0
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
    if timeout_field and timeout_field in arguments:
        requested = _positive_timeout(
            arguments[timeout_field], field=f"参数 {timeout_field}",
        )
        if timeout_field == "timeout_ms":
            requested /= 1000.0
        grace = float(tool.timeout_grace_seconds)
        if not math.isfinite(grace) or grace < 0 or grace > 30:
            raise ToolValidationError(
                f"工具 {tool.name} timeout_grace_seconds 必须在 0..30 秒之间"
            )
        return requested + grace
    return default


def _legacy_tool_timeout(
    tool: ToolDefinition,
    arguments: dict[str, Any],
    *,
    default: float,
    context: dict[str, Any] | None,
) -> float:
    """Preserve retired-call timeout behavior until the retirement window ends."""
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
