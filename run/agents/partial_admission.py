"""Partial admission of invalid tool calls inside an agent model attempt."""
from __future__ import annotations

from typing import Any

from provider.protocol.enums import ResponseStatus
from run.tools import (
    batch_can_admit_independently,
    partition_tool_call_batch,
    response_invalid_tool_arguments_error,
    tool_argument_repair_hint,
)


def advertised_tool_schemas(tool_definitions: Any, registry_tools: dict[str, Any]) -> dict[str, Any]:
    schemas = {tool.name: tool.parameters for tool in tool_definitions}
    for definition in registry_tools.values():
        if not getattr(definition, "advertised", True):
            schemas.setdefault(definition.name, definition.input_schema)
    return schemas


def validate_response_calls(
    response: Any,
    calls: list[Any],
    advertised_schemas: dict[str, Any],
    registry_tools: dict[str, Any],
    *,
    retry_limit: int,
    retry_count: int,
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
    provider_error = response_invalid_tool_arguments_error(response)
    valid_calls, invalid_calls, invalid = partition_tool_call_batch(
        calls, advertised_schemas, registry_tools=registry_tools,
    )
    response_level_error = (
        provider_error is not None
        and response.status in {ResponseStatus.INCOMPLETE, ResponseStatus.FAILED}
    )
    has_invalid = bool(invalid_calls or provider_error)
    partial_admission = (
        bool(valid_calls)
        and bool(invalid_calls)
        and not response_level_error
        and retry_count < retry_limit
        and batch_can_admit_independently(calls, registry_tools)
    )
    receipts: dict[str, dict[str, Any]] = {}
    if partial_admission:
        diagnostics = (invalid or {}).get("invalid_tool_calls") or []
        for index, call in enumerate(invalid_calls):
            diag = diagnostics[index] if index < len(diagnostics) else None
            call_hint = tool_argument_repair_hint(
                {"incomplete_details": {"invalid_tool_calls": [diag]}}
                if diag else (invalid or {}),
                advertised_schemas,
            )
            message = (
                "该调用参数未通过校验，未执行；同批其他独立合法调用已照常执行。"
                "请按当前工具 Schema 修正该调用参数后重新提出。"
            )
            if call_hint:
                message = f"{message} {call_hint}"
            receipts[call.call_id] = {
                "ok": False,
                "execution": {"executed": False},
                "error": {
                    "code": "invalid_tool_arguments",
                    "message": message,
                },
            }
    invalid_error = provider_error or invalid if has_invalid else None
    return invalid_error, receipts


def record_invalid_receipt(attempt: Any, call: Any, payload: dict[str, Any], iteration: int) -> None:
    attempt.tool_records.append({
        "id": call.call_id,
        "name": call.name,
        "arguments": call.arguments,
        "status": "invalid_arguments",
        "duplicate": False,
        "result": payload,
        "iteration": iteration,
        "consecutive_identical_calls": 0,
    })
    attempt.stream.result(call.call_id, payload, "invalid_arguments", duration_ms=0)
    attempt.progress(
        "tool_finished", iteration=iteration, tool_name=call.name,
        tool_call_id=call.call_id, tool_status="invalid_arguments",
        arguments=call.arguments, result=payload, elapsed_ms=0,
        summary="参数校验失败",
    )
