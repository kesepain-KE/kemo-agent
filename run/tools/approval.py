"""工具审批、背景信息和描述接口的预留位置。

这三个接口目前只是预留，暂时不做工具审批，默认实现恒放行，不读取配置、不做
IO，也不会阻碍个人智能运行。将来工具审批要嵌入模型：模型读取描述接口和背景
信息接口的结果，自己判断，再通过审批接口的返回值或某个工具发起审批。届时只
需要修改本模块的默认实现，以及模型侧的提示词或工具定义，不必重新寻找执行落点。

当前不实现审批，是因为审批流程本身复杂，贸然加入会阻碍个人智能的正常运行。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from run.tools.contracts import ToolAnnotations, ToolProposal

if TYPE_CHECKING:
    from run.tools.registry import ToolDefinition


_MAX_VALUE_LENGTH = 160
_MAX_DESCRIPTION_LENGTH = 600
_SENSITIVE_KEY_PARTS = (
    "password", "passwd", "secret", "token", "api_key", "apikey", "authorization",
    "cookie", "credential", "private_key", "access_key", "client_secret",
)
_SENSITIVE_TEXT = re.compile(
    r"(?i)(\b(?:bearer|token|api[_-]?key|secret|password|passwd)\s*[:=]\s*)([^\s,;&]+)"
)


@dataclass(frozen=True, slots=True)
class ApprovalDecision:
    """模型侧审批结果；当前默认实现只返回 ``allow``。"""

    outcome: str
    reason: str = ""


@dataclass(frozen=True, slots=True)
class ApprovalRequirement:
    """Result of inspecting one ToolProposal.  The default hook always allows."""

    outcome: str = "allow"
    reason: str = ""


@runtime_checkable
class ApprovalHook(Protocol):
    """Single inspection interface; rules/UI/sandbox are intentionally absent."""

    def inspect(self, proposal: ToolProposal) -> ApprovalRequirement:
        ...


class NoopApprovalHook:
    """Default hook: always allow and never read external state."""

    def inspect(self, proposal: ToolProposal) -> ApprovalRequirement:
        del proposal
        return ApprovalRequirement("allow", "")


def _sensitive_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)


def _truncate(value: str) -> str:
    if len(value) <= _MAX_VALUE_LENGTH:
        return value
    return value[: _MAX_VALUE_LENGTH - 1] + "…"


def _redact_text(value: str, *, key: str = "") -> str:
    if key and _sensitive_key(key):
        return "[已省略敏感字段]"
    value = _SENSITIVE_TEXT.sub(r"\1[已省略]", value)
    if key == "url" and (parts := urlsplit(value)).query:
        query = [
            (name, "[已省略]") if _sensitive_key(name) else (name, item)
            for name, item in parse_qsl(parts.query, keep_blank_values=True)
        ]
        value = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    return _truncate(value)


def _safe_value(value: Any, *, key: str = "") -> Any:
    if key and _sensitive_key(key):
        return "[已省略敏感字段]"
    if isinstance(value, str):
        return _redact_text(value, key=key)
    if isinstance(value, dict):
        return {
            str(item_key): _safe_value(item_value, key=str(item_key))
            for item_key, item_value in value.items()
            if not _sensitive_key(str(item_key))
        }
    if isinstance(value, (list, tuple)):
        return [_safe_value(item) for item in value[:20]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _truncate(str(value))


def _action_and_target(
    tool_name: str, arguments: dict[str, Any],
    *, definition: ToolDefinition | None = None,
) -> tuple[str, dict[str, Any]]:
    operation = _definition_field(definition, "operation", "")
    action = str(operation or arguments.get("action") or "调用")
    target: dict[str, Any] = {}
    if tool_name == "shell":
        for key in ("command", "working_dir", "job_id", "label"):
            if key in arguments:
                target[key] = _safe_value(arguments[key], key=key)
    elif tool_name == "file":
        for key in ("path", "dst_path"):
            if key in arguments:
                target[key] = _safe_value(arguments[key], key=key)
    elif tool_name == "external_message":
        for key in ("platform", "target", "chat_type", "file_path", "message"):
            if key in arguments:
                target[key] = _safe_value(arguments[key], key=key)
    elif tool_name == "network":
        for key in ("url", "reader_service", "strategy"):
            if key in arguments:
                target[key] = _safe_value(arguments[key], key=key)
    elif tool_name == "expand_call":
        for key in ("scope", "module", "command"):
            if key in arguments:
                target[key] = _safe_value(arguments[key], key=key)
    elif tool_name == "memory_manage":
        for key in ("tier", "filename", "memory_ref", "query", "id"):
            if key in arguments:
                target[key] = _safe_value(arguments[key], key=key)
    elif tool_name == "task_time":
        for key in ("task_id", "title", "type", "time", "next_run_at"):
            if key in arguments:
                target[key] = _safe_value(arguments[key], key=key)
    elif tool_name == "subagent_dispatch":
        for key in ("agent", "task_id", "result_pointer"):
            if key in arguments:
                target[key] = _safe_value(arguments[key], key=key)
    else:
        for key, value in arguments.items():
            if key not in {"action"} and not _sensitive_key(str(key)):
                target[str(key)] = _safe_value(value, key=str(key))
    return action, target


def _definition_field(definition: ToolDefinition | None, name: str, default: str = "") -> str:
    if definition is None:
        return default
    return str(getattr(definition, name, default) or default)


def _argument_summary(arguments: dict[str, Any]) -> str:
    summary = _safe_value(arguments)
    return _truncate(repr(summary))


def describe_tool_call(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    definition: ToolDefinition | None = None,
) -> str:
    """返回模型可直接阅读的一句话调用描述，不包含凭据类字段。"""

    action, target = _action_and_target(tool_name, arguments, definition=definition)
    target_text = ", ".join(f"{key}={value}" for key, value in target.items()) or "无明确目标"
    description = (
        f"工具 {tool_name} 将执行{action}；目标：{target_text}；参数摘要：{_argument_summary(arguments)}"
    )
    return description if len(description) <= _MAX_DESCRIPTION_LENGTH else (
        description[: _MAX_DESCRIPTION_LENGTH - 1] + "…"
    )


def approval_context(
    tool_name: str,
    arguments: dict[str, Any],
    context: dict[str, Any],
    *,
    definition: ToolDefinition | None = None,
) -> dict[str, Any]:
    """组装供模型判断审批所需的纯数据上下文；本函数不做 IO。"""

    action, target = _action_and_target(tool_name, arguments, definition=definition)
    source = str(context.get("source") or "")
    unattended = source.startswith("background:") or source in {"subagent", "store"}
    return {
        "tool_name": tool_name,
        "permission": _definition_field(definition, "permission", "unknown"),
        "execution_mode": _definition_field(definition, "execution_mode", "unknown"),
        "action": action,
        "target": target,
        "description": describe_tool_call(tool_name, arguments, definition=definition),
        "source": source,
        "unattended": unattended,
        "session_id": context.get("session_id", ""),
        "integration_id": context.get("integration_id", ""),
        "task_id": context.get("task_id", ""),
        "task_plan_id": context.get("task_plan_id", context.get("plan_id", "")),
        "retry_recovery": bool(
            context.get("retry_recovery", context.get("is_retry_recovery", False))
        ),
    }


def build_tool_proposal(
    tool_name: str,
    arguments: dict[str, Any],
    context: dict[str, Any] | None = None,
    *,
    definition: ToolDefinition | None = None,
) -> ToolProposal:
    """Build the sanitized proposal shared by the approval interface."""
    action, target = _action_and_target(tool_name, arguments, definition=definition)
    annotations = getattr(definition, "annotations", None)
    if not isinstance(annotations, ToolAnnotations):
        annotations = ToolAnnotations.from_mapping(annotations or {})
    display = describe_tool_call(tool_name, arguments, definition=definition)
    writes: list[str] = []
    if not annotations.read_only:
        for key in ("path", "dst_path"):
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                writes.append(value.strip())
    return ToolProposal.build(
        tool_name,
        action,
        arguments,
        display=display,
        annotations=annotations,
        permission=_definition_field(definition, "permission", "unknown"),
        target=target,
        expected_writes=writes,
        context={
            key: value for key, value in (context or {}).items()
            if key in {
                "source", "session_id", "integration_id", "task_id",
                "task_plan_id", "plan_id", "retry_recovery",
                "is_retry_recovery",
            }
        },
    )


def check_tool_approval(
    tool_name: str,
    arguments: dict[str, Any],
    context: dict[str, Any],
    *,
    definition: ToolDefinition | None = None,
) -> ApprovalDecision:
    """审批接口预留：暂时不做审批，恒定放行且不读取外部状态。"""

    proposal = build_tool_proposal(tool_name, arguments, context, definition=definition)
    requirement = NoopApprovalHook().inspect(proposal)
    return ApprovalDecision(requirement.outcome, requirement.reason)
