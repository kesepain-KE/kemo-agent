"""Shared recovery helpers for malformed Provider tool arguments."""

from __future__ import annotations

from collections.abc import Mapping
import copy
import re
from typing import Any

from provider.protocol.enums import ResponseStatus
from provider.protocol.diagnostics import (
    invalid_tool_call_diagnostic,
    safe_invalid_tool_details,
    safe_parse_error,
    safe_provider_message,
)
from provider.protocol.models import KemoResponse, ToolCallItem
from provider.tool_arguments import bounded_json_length, normalize_tool_arguments


INVALID_TOOL_ARGUMENTS_STOP_REASON = "invalid_tool_arguments"
PROVIDER_TOOL_ARGUMENTS_ERROR = "ProviderToolArgumentsError"
_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.:/-]+$")


def _safe_identifier(value: Any) -> str:
    text = str(value or "").strip()[:160]
    return text if text and _SAFE_IDENTIFIER_RE.fullmatch(text) else ""


def _validate_one_tool_call(
    call: Any,
    tool_schemas: dict[str, dict[str, Any]],
    *,
    registry_tools: Mapping[str, Any] | None = None,
    native_replay: bool = False,
) -> dict[str, Any] | None:
    from run.tools import ToolValidationError, validate_arguments

    name = str(getattr(call, "name", "") or "").strip()
    call_id = str(getattr(call, "id", "") or getattr(call, "call_id", ""))
    arguments = getattr(call, "arguments", None)
    raw_arguments = getattr(call, "arguments_raw", None)
    parse_error = getattr(call, "parse_error", None)
    parse_kind = (
        str(parse_error.get("kind") or "").strip().casefold()
        if isinstance(parse_error, dict)
        else ""
    )
    arguments_available = (
        raw_arguments is not None
        if parse_error is not None
        else raw_arguments is not None or isinstance(arguments, dict)
    )
    diagnostic: dict[str, Any] = {
        **(
            {"call_id": _safe_identifier(call_id)}
            if _safe_identifier(call_id)
            else {}
        ),
        **(
            {"name": _safe_identifier(name)}
            if _safe_identifier(name)
            else {}
        ),
        "arguments_diagnostic": {
            "available": arguments_available,
            "length": (
                len(raw_arguments)
                if isinstance(raw_arguments, str)
                else (
                    bounded_json_length(arguments)
                    if isinstance(arguments, dict) and not parse_kind
                    else 0
                )
            ),
            "content_omitted": True,
            "json_root_expected": "object",
        },
    }
    if isinstance(parse_error, dict):
        diagnostic["parse_error"] = safe_parse_error(parse_error, raw_arguments=raw_arguments)
    schema = tool_schemas.get(name)
    definition = registry_tools.get(name) if registry_tools is not None else None
    if registry_tools is not None and isinstance(arguments, dict) and "action" in arguments:
        legacy_definition = registry_tools.get(f"__legacy__{name}")
        legacy_properties = (
            legacy_definition.input_schema.get("properties")
            if legacy_definition is not None
            and isinstance(legacy_definition.input_schema, dict) else None
        )
        if legacy_definition is not None and isinstance(legacy_properties, dict) and "action" in legacy_properties:
            definition = legacy_definition
            schema = legacy_definition.input_schema
    if schema is None and definition is not None and not getattr(definition, "advertised", True):
        schema = getattr(definition, "input_schema", None)
    if "parse_error" in diagnostic:
        pass
    elif schema is None and registry_tools is not None and name not in registry_tools:
        diagnostic["validation_error"] = {"kind": "unknown_tool"}
    elif schema is None and tool_schemas:
        diagnostic["validation_error"] = {"kind": "unknown_tool"}
    elif schema is None:
        # An empty advertised schema means this runtime has no executable
        # tools. Keep the legacy pending-call path so cancellation can still
        # pair the call with a terminal result; execution will reject it.
        return None
    elif not isinstance(arguments, dict):
        diagnostic["validation_error"] = {"kind": "arguments_not_object"}
    else:
        if not native_replay:
            normalize_tool_arguments(call, schema, definition)
        arguments = call.arguments
        try:
            validate_arguments(schema, arguments)
        except ToolValidationError as exc:
            properties = schema.get("properties") or {}
            required = schema.get("required") or []
            details: dict[str, Any] = {"kind": "schema"}
            if exc.field and exc.kind:
                details["errors"] = [{"kind": exc.kind, "path": f"arguments.{exc.field}"}]
            if isinstance(required, list):
                missing = [
                    str(field)
                    for field in required
                    if isinstance(field, str) and field not in arguments
                ]
                if missing:
                    details["kind"] = "missing_required"
                    details["missing"] = missing[:64]
            if schema.get("additionalProperties") is False and isinstance(
                properties, dict
            ):
                extras = [
                    str(field) for field in arguments if field not in properties
                ]
                if extras:
                    details["kind"] = "additional_properties"
                    details["extra"] = extras[:64]
            diagnostic["validation_error"] = details
    if "parse_error" in diagnostic or "validation_error" in diagnostic:
        return diagnostic
    return None


def _invalid_batch_error(invalid_calls: list[dict[str, Any]]) -> dict[str, Any]:
    first = invalid_calls[0]
    result: dict[str, Any] = {
        "message": "Provider 返回的工具参数未通过 Schema 校验",
        "exception_type": PROVIDER_TOOL_ARGUMENTS_ERROR,
        "phase": "provider",
        "stop_reason": INVALID_TOOL_ARGUMENTS_STOP_REASON,
        "invalid_tool_calls": invalid_calls,
        "incomplete_details": safe_invalid_tool_details({"invalid_tool_calls": invalid_calls}),
    }
    if first.get("name"):
        result["tool_name"] = first["name"]
        result["message"] = f"Provider 返回的工具 {first['name']!r} 参数未通过 Schema 校验"
        validation_error = first.get("validation_error")
        if isinstance(validation_error, dict):
            missing = validation_error.get("missing")
            if isinstance(missing, list) and missing:
                result["message"] = (
                    f"Provider 返回的工具 {first['name']!r} 缺少必填参数："
                    + ", ".join(str(field) for field in missing[:64])
                )
    return result


def partition_tool_call_batch(
    calls: list[Any],
    tool_schemas: dict[str, dict[str, Any]],
    *,
    registry_tools: Mapping[str, Any] | None = None,
    native_replay: bool = False,
) -> tuple[list[Any], list[Any], dict[str, Any] | None]:
    """Split a tool-call batch into valid calls, invalid calls, and sanitized error detail."""
    valid_calls: list[Any] = []
    invalid_calls: list[Any] = []
    invalid_diagnostics: list[dict[str, Any]] = []
    for call in calls:
        diagnostic = _validate_one_tool_call(
            call,
            tool_schemas,
            registry_tools=registry_tools,
            native_replay=native_replay,
        )
        if diagnostic is not None:
            invalid_calls.append(call)
            invalid_diagnostics.append(diagnostic)
        else:
            valid_calls.append(call)
    if not invalid_diagnostics:
        return valid_calls, invalid_calls, None
    return valid_calls, invalid_calls, _invalid_batch_error(invalid_diagnostics)


def validate_tool_call_batch(
    calls: list[Any],
    tool_schemas: dict[str, dict[str, Any]],
    *, native_replay: bool = False,
) -> dict[str, Any] | None:
    """Validate a complete Provider tool-call batch before any execution.

    The returned payload contains only names, field names, and argument lengths;
    it never includes raw argument values.  A single invalid call invalidates the
    whole batch so parallel calls cannot partially create side effects.
    """
    return partition_tool_call_batch(
        calls, tool_schemas, native_replay=native_replay,
    )[2]


def invalid_tool_call_error(item: ToolCallItem) -> dict[str, Any]:
    """Return the stable runtime error for one malformed tool call."""

    diagnostic = invalid_tool_call_diagnostic(
        call_id=item.call_id,
        name=item.name,
        raw_arguments=item.arguments_raw,
        parse_error=item.parse_error,
    )
    safe_call_id = str(diagnostic.get("call_id") or "")
    safe_tool_name = str(diagnostic.get("name") or "unknown_tool")
    return {
        "message": f"Provider 返回的工具 {safe_tool_name!r} 参数不是完整 JSON 对象",
        "exception_type": PROVIDER_TOOL_ARGUMENTS_ERROR,
        "phase": "provider",
        "stop_reason": INVALID_TOOL_ARGUMENTS_STOP_REASON,
        "call_id": safe_call_id,
        "tool_name": safe_tool_name,
        "parse_error": diagnostic["parse_error"],
        "arguments_diagnostic": diagnostic["arguments_diagnostic"],
        "incomplete_details": safe_invalid_tool_details({"invalid_tool_calls": [diagnostic]}),
    }


def is_invalid_tool_arguments_error(error: Any) -> bool:
    if not isinstance(error, dict):
        return False
    for key in ("stop_reason", "exception_type", "type", "category", "code"):
        value = str(error.get(key) or "").strip().casefold()
        if value in {
            INVALID_TOOL_ARGUMENTS_STOP_REASON,
            PROVIDER_TOOL_ARGUMENTS_ERROR.casefold(),
        }:
            return True
    for key in ("incomplete_details", "details"):
        details = error.get(key)
        if not isinstance(details, dict):
            continue
        if (
            str(details.get("reason") or "").strip().casefold()
            == INVALID_TOOL_ARGUMENTS_STOP_REASON
        ):
            return True
        nested = details.get("details")
        if isinstance(nested, dict) and (
            str(nested.get("reason") or "").strip().casefold()
            == INVALID_TOOL_ARGUMENTS_STOP_REASON
        ):
            return True
    return False


def invalid_tool_name(error: dict[str, Any]) -> str:
    direct = str(error.get("tool_name") or "").strip()
    if direct:
        return direct
    details = error.get("incomplete_details")
    if not isinstance(details, dict):
        return ""
    invalid_calls = details.get("invalid_tool_calls")
    if not isinstance(invalid_calls, list):
        return ""
    for item in invalid_calls:
        if isinstance(item, dict) and str(item.get("name") or "").strip():
            return str(item["name"]).strip()
    return ""


def response_invalid_tool_arguments_error(
    response: KemoResponse,
) -> dict[str, Any] | None:
    """Normalize native and compatibility response failures before execution."""

    invalid_call = next(
        (
            item
            for item in response.output
            if isinstance(item, ToolCallItem) and item.parse_error is not None
        ),
        None,
    )
    if invalid_call is not None:
        return invalid_tool_call_error(invalid_call)
    classified = False
    if response.status == ResponseStatus.INCOMPLETE:
        details = response.incomplete_details
    elif response.status == ResponseStatus.FAILED and response.error is not None:
        try:
            provider_error = response.error.model_dump(
                mode="json", exclude_none=True
            )
        except Exception:
            provider_error = {}
        if not is_invalid_tool_arguments_error(provider_error):
            return None
        classified = True
        details = provider_error.get("details")
    else:
        return None
    if details is not None and hasattr(details, "model_dump"):
        try:
            details = details.model_dump(mode="json", exclude_none=True)
        except Exception:
            details = None
    if not isinstance(details, dict):
        return None
    nested = details.get("details")
    if isinstance(nested, dict):
        details = {**nested, **details}
    if not classified and not is_invalid_tool_arguments_error({"details": details}):
        return None
    safe_details = safe_invalid_tool_details(details)
    error: dict[str, Any] = {
        "message": "Provider 返回的工具参数未通过校验",
        "exception_type": PROVIDER_TOOL_ARGUMENTS_ERROR,
        "phase": "provider",
        "stop_reason": INVALID_TOOL_ARGUMENTS_STOP_REASON,
        "incomplete_details": safe_details,
    }
    invalid_calls = safe_details.get("invalid_tool_calls", [])
    if (details.get("subagent_status_only") is True and len(invalid_calls) == 1
            and invalid_calls[0].get("name") in {"subagent_dispatch", "agent_status"}):
        error["subagent_status_only"] = True
    name = invalid_tool_name(error)
    if name:
        error["tool_name"] = name
        error["message"] = f"Provider 返回的工具 {name!r} 参数未通过校验"
    return error


def tool_argument_repair_hint(error: dict[str, Any], schemas: dict[str, dict[str, Any]]) -> str:
    """Explain syntax errors or known schema paths without echoing argument values."""
    details = safe_invalid_tool_details(error.get("incomplete_details"))
    types = {
        "number": "JSON 数字", "integer": "JSON 整数", "null": "null", "boolean": "JSON 布尔值",
        "string": "JSON 字符串", "array": "JSON 数组", "object": "JSON 对象",
    }
    for call in details.get("invalid_tool_calls", []):
        name = call.get("name")
        validation = call.get("validation_error", {})
        if name and (name not in schemas or validation.get("kind") in ("unknown_tool", "temporarily_unavailable")):
            return f"当前请求未提供工具 {name}，请勿再次调用。改用当前可用工具，无法继续时说明阻碍。"
        if parse := call.get("parse_error"):
            location = f"（第 {parse['line']} 行，第 {parse['column']} 列）" if "line" in parse and "column" in parse else ""
            hint = f"{parse['message']}{location}。"
            if parse.get("syntax") == "invalid_escape":
                hint += (
                    r"JSON 字符串里的字面反斜杠要写成 \\；例如 Shell 的 \( 和 \) 要写成 \\( 和 \\)。"
                    "如果只是把括号作为 Shell 参数，可以改用单引号包住括号，避免两层转义。"
                )
            elif parse["kind"] == "invalid_json":
                hint += (
                    "请检查引号、括号和字符串转义。"
                    r"例如 Shell 需要的 \( 和 \) 在 JSON 字符串里要写成 \\( 和 \\)。"
                )
            return hint
        if name not in schemas:
            continue
        if validation.get("kind") == "missing_required":
            fields = "、".join(schemas[name].get("required") or [])
            return f"工具 {name} 缺少必填参数，请补齐：{fields}。" if fields else f"请补齐工具 {name} 的必填参数。"
        if validation.get("kind") == "additional_properties":
            return f"工具 {name} 存在未声明的参数，请移除多余字段。"
        if validation.get("kind") == "schema":
            return f"工具 {name} 的参数不符合声明，请核对必填字段、字段类型和取值范围。"
        for item in validation.get("errors", []):
            path, kind = item["path"], item["kind"]
            rule = schemas[name]
            for field, index in re.findall(r"\.([A-Za-z_][A-Za-z0-9_-]*)|\[([0-9]+)\]", path):
                rule = (rule.get("items") if index else (rule.get("properties") or {}).get(field))
                if not isinstance(rule, dict):
                    break
            if not isinstance(rule, dict):
                continue
            if kind != "type":
                hint = f"{name}.{path} 未满足 Schema 的 {kind} 约束。"
                if kind in ("minimum", "maximum") and kind in rule:
                    hint += f"边界值为 {rule[kind]}。"
                if kind == "enum" and "enum" in rule:
                    hint += safe_provider_message(rule.get("description"), "")
                return hint
            declared = rule.get("type")
            expected = [declared] if isinstance(declared, str) else (declared or [])
            labels = [types[key] for key in expected if key in types]
            if labels:
                suffix = " 数字不要加引号。" if {"number", "integer"}.intersection(expected) else ""
                return f"{name}.{path} 类型不符，应为{'或'.join(labels)}。{suffix}"
    return ""


def tool_argument_repair_instruction(
    *, tool_name: str, retry_number: int, field_hint: str = "", partial: bool = False,
) -> str:
    target = f"工具 {tool_name!r}" if tool_name else "刚才的工具"
    schema_hint = f"\n{field_hint}\n" if field_hint else ""
    scope_note = (
        "该调用未执行（同批其他合法独立调用已执行）" if partial else "该批次未执行"
    )
    return (
        "[provider_tool_argument_repair]\n"
        f"上一次生成{target}的参数未通过校验，{scope_note}。这是第 {retry_number} 次纠错。\n"
        f"{schema_hint}"
        "继续完成同一任务，可以换用等价的、更简单的调用，或把并行调用拆成逐个执行。"
        "依据已有的成功结果继续，不要重做已成功的操作。"
        "通过工具调用通道提交符合当前 Schema 的完整 JSON 对象，不要重复解释或把参数放进正文。\n"
        "[/provider_tool_argument_repair]"
    )


def messages_with_tool_argument_repair(
    messages: list[dict[str, Any]],
    *,
    tool_name: str,
    retry_number: int,
) -> list[dict[str, Any]]:
    """Add a transient correction without changing durable conversation messages."""

    repaired = copy.deepcopy(messages)
    correction = tool_argument_repair_instruction(
        tool_name=tool_name,
        retry_number=retry_number,
    )
    if repaired and repaired[0].get("role") == "system":
        content = repaired[0].get("content")
        if isinstance(content, str):
            repaired[0]["content"] = f"{content.rstrip()}\n\n{correction}"
            return repaired
    repaired.insert(0, {"role": "system", "content": correction})
    return repaired


def system_prompt_with_tool_argument_repair(
    system_prompt: str,
    *,
    error: dict[str, Any],
    retry_number: int,
    schemas: dict[str, dict[str, Any]],
) -> str:
    correction = tool_argument_repair_instruction(
        tool_name=invalid_tool_name(error),
        retry_number=retry_number,
        field_hint=tool_argument_repair_hint(error, schemas),
        partial=bool(error.get("partial_batch")),
    )
    return f"{system_prompt.rstrip()}\n\n{correction}"
