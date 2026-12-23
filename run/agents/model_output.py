"""Validation at the sub-agent model boundary, before dispatch or private storage."""
from __future__ import annotations

from itertools import groupby

from provider.protocol.models import (
    KemoResponse, MessageItem, ReasoningItem, ToolCallItem, ToolDefinition, ToolResultItem, text_from_content,
)
from run.agents.contracts import AgentInputError, AgentOutputError, _parse_json_object, validate_json_schema
from run.agents.model_failures import missing_final_answer


STRUCTURED_OUTPUT_TOOL_NAME = "submit_structured_output"


def validation_schemas(schemas: list[dict], advertised: list[ToolDefinition]) -> dict[str, dict]:
    # A temporarily unavailable tool still has a declared argument contract.
    result = {}
    for raw in schemas:
        nested = raw.get("function")
        function = nested if isinstance(nested, dict) else raw
        name = str(function.get("name") or "").strip()
        parameters = function.get("parameters") or function.get("input_schema")
        if name and isinstance(parameters, dict):
            result[name] = parameters
    result.update((tool.name, tool.parameters) for tool in advertised if isinstance(tool.parameters, dict))
    return result


def parse_final_text(text: str, schema: dict, *, managed_worker: bool = False, data_only: bool = False) -> dict:
    if not data_only and not text.strip():
        raise missing_final_answer()
    try:
        # Only the free-form worker accepts a complete list of records as an items envelope.
        wrap = managed_worker and schema == {"type": "object", "additionalProperties": True}
        data = _parse_json_object(text, wrap_items=wrap, data_only=data_only)
        validate_json_schema(data, schema)
        return data
    except (AgentInputError, AgentOutputError) as exc:
        if isinstance(exc, AgentOutputError) and exc.stage == "empty_output":
            raise
        stage = "schema" if isinstance(exc, AgentInputError) else "json_parse"
        raise AgentOutputError(str(exc), raw_text=text, stage=stage) from exc


def guard_json_output(response: KemoResponse, context) -> dict | None:
    """Check data-only responses before card storage, reasoning replay or tool dispatch."""
    guard = context.json_output_guard
    # Reasoning can be replayed without ever becoming a text card. Inspect the
    # supplied fields as-is; never decode or rewrite opaque provider state.
    for _, group in groupby(response.output, key=type):
        thoughts = [item for item in group if isinstance(item, ReasoningItem)]
        for item in thoughts:
            guard(item.model_dump(mode="json", exclude_none=True))
        if len(thoughts) > 1:
            # Adapters concatenate adjacent fragments, with or without a summary fallback.
            guard("".join(item.content or "" for item in thoughts))
            guard("".join(item.content or item.summary or "" for item in thoughts))
    calls = [item for item in response.output if isinstance(item, ToolCallItem)]
    if (any(isinstance(item, ToolResultItem) for item in response.output)
            or (calls and (not context.structured_output_tool or len(calls) != 1
                           or calls[0].name != STRUCTURED_OUTPUT_TOOL_NAME))):
        raise AgentOutputError("只读 JSON 任务不接受业务工具调用")
    messages = [item for item in response.output if isinstance(item, MessageItem)]
    text = "".join(text_from_content(item.content) for item in messages)
    guard(text)
    for message in messages:
        guard(message.model_dump(mode="json", exclude_none=True, exclude={"content"}))
        if message.refusal or any(block.type == "refusal" for block in message.content):
            raise AgentOutputError("只读 JSON 请求被明确拒绝")
        if any(block.type != "text" for block in message.content):
            raise AgentOutputError("只读 JSON 任务只接受文本或结构化提交", stage="schema")
    if calls:
        guard(calls[0].arguments)
        return None  # The structured submission still goes through the tool contract.
    data = parse_final_text(text, context.definition.output_schema, data_only=True)
    guard(data)
    return data
