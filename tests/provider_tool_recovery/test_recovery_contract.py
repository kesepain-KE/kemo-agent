from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from provider.protocol.enums import ErrorCode, ResponseStatus
from provider.protocol.models import (
    KemoResponse,
    Measurement,
    ModelCapabilities,
    ToolCallItem,
    UnifiedError,
    Usage,
)
from provider.schema import ToolCall
from provider.tool_arguments import parse_tool_arguments
from run.agents import AgentRunError, AgentRunner
from run.tools import (
    response_invalid_tool_arguments_error,
    validate_tool_call_batch,
)


EXPECTED_SUMMARY = {
    "title": "工具参数恢复成功",
    "summary": "子代理重新生成了完整的结构化工具参数，并成功通过输出结构校验后提交历史摘要结果。",
}


def _usage() -> Usage:
    return Usage(
        input_tokens=2,
        output_tokens=1,
        total_tokens=3,
        measurement=Measurement.model_validate({
                        'mode': "provider",
                        'exact': True,
                    }),
    )


class RecoveryProvider:
    def __init__(self, responses: list[KemoResponse]) -> None:
        self.responses = list(responses)
        self.requests = []

    def capabilities(self, model: str, *, capabilities_url: str | None = None):
        del capabilities_url
        return ModelCapabilities.model_validate(
            {
                "model": model,
                "task": "llm",
                "reasoning": {"supported": False, "efforts": [], "summary": False},
            }
        )

    def create(self, request):
        self.requests.append(request)
        return self.responses.pop(0).model_copy(
            update={"request_id": request.request_id, "model": request.model}
        )


def _response_with_tool(
    *,
    arguments: dict,
    parse_error: dict | None = None,
    arguments_raw: str | None = None,
) -> KemoResponse:
    return KemoResponse(
        request_id="req_placeholder",
        status=ResponseStatus.COMPLETED,
        model="mock",
        output=[
            ToolCallItem(
                id="call_tool_item",
                call_id="callid_tool_call",
                name="submit_structured_output",
                arguments=arguments,
                arguments_raw=arguments_raw,
                parse_error=parse_error,
            )
        ],
        usage=_usage(),
    )


def _runner(provider: RecoveryProvider, root: Path, *, retries: int | None = None) -> AgentRunner:
    repository = Path(__file__).resolve().parents[2]
    shutil.copytree(repository / "agents/history_summary", root / "agents/history_summary")
    (root / "users/alice").mkdir(parents=True)
    config = {
        "provider": {
            "type": "kemo",
            "base_url": "http://127.0.0.1:1",
            "api_key_env": "KEMO_API_KEY",
            "model": "mock",
        },
        "tools": {
            "enabled": True,
            "timeout": 2,
            "max_iterations": 4,
            **({"invalid_tool_arguments_retries": retries} if retries is not None else {}),
        },
    }
    return AgentRunner(
        root,
        "alice",
        config=config,
        provider_factory=lambda _: provider,
    )


def _history_summary_input() -> dict:
    return {
        "trigger": "session_closed",
        "session_id": "conv_provider_recovery",
        "target_seq": 2,
        "records": [
            {"seq": 1, "role": "user", "text": "问题"},
            {"seq": 2, "role": "assistant", "text": "回答"},
        ],
    }


def test_native_parse_error_is_normalized_before_tool_execution() -> None:
    raw_arguments = '{"api_key":"sk-provider-secret-value'
    response = _response_with_tool(
        arguments={},
        arguments_raw=raw_arguments,
        parse_error={"message": "Unterminated sk-provider-secret-value"},
    )

    error = response_invalid_tool_arguments_error(response)

    assert error is not None
    assert error["stop_reason"] == "invalid_tool_arguments"
    assert error["tool_name"] == "submit_structured_output"
    assert "arguments_raw" not in error
    assert error["arguments_diagnostic"] == {
        "available": True,
        "length": len(raw_arguments),
        "content_omitted": True,
        "json_root_expected": "object",
    }
    assert error["parse_error"]["message"] == "工具参数 JSON 解析失败"
    serialized = json.dumps(error, ensure_ascii=False)
    assert "sk-provider-secret-value" not in serialized


def test_missing_arguments_diagnostic_does_not_report_synthetic_empty_object() -> None:
    call = ToolCall(
        id="tool-item",
        name="file",
        arguments={},
        parse_error={"kind": "missing_arguments"},
    )
    error = validate_tool_call_batch(
        [call],
        {
            "file": {
                "type": "object",
                "properties": {"action": {"type": "string"}},
                "required": ["action"],
            }
        },
    )

    assert error is not None
    diagnostic = error["invalid_tool_calls"][0]["arguments_diagnostic"]
    assert diagnostic["available"] is False
    assert diagnostic["length"] == 0


def test_batch_validation_does_not_recursively_serialize_deep_arguments() -> None:
    arguments = {}
    for _ in range(3000):
        arguments = {"nested": arguments}
    call = ToolCall(
        id="tool-item",
        name="file",
        arguments=arguments,
    )

    assert validate_tool_call_batch([call], {}) is None


def test_batch_parse_error_kind_is_allowlisted() -> None:
    call = ToolCall(
        id="tool-item",
        name="file",
        arguments={},
        parse_error={"kind": "password=diagnostic-secret"},
    )
    error = validate_tool_call_batch([call], {"file": {"type": "object"}})

    assert error is not None
    assert error["invalid_tool_calls"][0]["parse_error"]["kind"] == "invalid_json"
    assert "diagnostic-secret" not in str(error)


def test_compatibility_incomplete_details_names_subagent_dispatch() -> None:
    response = KemoResponse.model_validate({
                   'request_id': "req_placeholder",
                   'status': ResponseStatus.INCOMPLETE,
                   'model': "mock",
                   'output': [],
                   'incomplete_details': {
            "reason": "invalid_tool_arguments",
            "details": {
                "debug": {"authorization": "Bearer gateway-secret"},
                "invalid_tool_calls": [
                    {
                        "name": "subagent_dispatch",
                        "call_id": "callid_subagent",
                        "arguments_raw": '{"password":"gateway-secret',
                        "parse_error": {"message": "gateway-secret"},
                    }
                ],
            },
        },
                   'usage': _usage(),
               })

    error = response_invalid_tool_arguments_error(response)

    assert error is not None
    assert error["stop_reason"] == "invalid_tool_arguments"
    assert error["tool_name"] == "subagent_dispatch"
    assert "subagent_dispatch" in error["message"]
    serialized = json.dumps(error, ensure_ascii=False)
    assert "gateway-secret" not in serialized
    assert "arguments_raw" not in serialized
    assert "debug" not in error["incomplete_details"]


def test_failed_response_error_details_identify_invalid_tool_arguments() -> None:
    response = KemoResponse(
        request_id="req_placeholder",
        status=ResponseStatus.FAILED,
        model="mock",
        output=[],
        error=UnifiedError(
            type="validation_error",
            code=ErrorCode.VALIDATION_ERROR,
            message="tool arguments rejected",
            details={
                "reason": "invalid_tool_arguments",
                "invalid_tool_calls": [
                    {"name": "subagent_dispatch", "call_id": "callid_subagent"}
                ],
            },
        ),
        usage=_usage(),
    )

    error = response_invalid_tool_arguments_error(response)

    assert error is not None
    assert error["stop_reason"] == "invalid_tool_arguments"
    assert error["tool_name"] == "subagent_dispatch"


def test_malformed_tool_identifier_cannot_bypass_diagnostic_redaction() -> None:
    response = KemoResponse(
        request_id="req_placeholder",
        status=ResponseStatus.REQUIRES_ACTION,
        model="mock",
        output=[
            ToolCallItem(
                id="call_tool_item",
                call_id="callid_identifier_secret",
                name="lookup",
                arguments={},
                arguments_raw="{",
                parse_error={"message": "invalid"},
            )
        ],
        usage=_usage(),
    )

    error = response_invalid_tool_arguments_error(response)

    assert error is not None
    serialized = json.dumps(error, ensure_ascii=False)
    assert "identifier-secret" not in serialized
    assert error["tool_name"] == "lookup"
    assert error["call_id"] == "callid_identifier_secret"


def test_subagent_retries_malformed_structured_tool_arguments(tmp_path: Path) -> None:
    arguments_raw = r'{"title":"未正确转义 \( 内容"}'
    invalid = parse_tool_arguments(arguments_raw)
    assert invalid.parse_error and invalid.parse_error["kind"] == "invalid_json"
    rejected = _response_with_tool(
        arguments={}, arguments_raw=arguments_raw, parse_error=invalid.parse_error,
    )
    provider = RecoveryProvider(
        [rejected] * 3 + [_response_with_tool(arguments=EXPECTED_SUMMARY)]
    )

    with patch.dict(os.environ, {"KEMO_API_KEY": "secret"}, clear=False):
        result = _runner(provider, tmp_path).run(
            "history_summary",
            _history_summary_input(),
            structured_output_tool=True,
            max_tokens=512,
        )

    assert result.data == EXPECTED_SUMMARY
    assert result.metadata["tool_argument_retries"] == 3
    assert len(provider.requests) == len({item.request_id for item in provider.requests}) == 4
    for retry, request in enumerate(provider.requests[1:], 1):
        assert request.attempt == retry + 1
        assert request.metadata["tool_argument_retry"] == retry
        assert "JSON 解析失败" in request.system_prompt and r"\\(" in request.system_prompt
        assert f"第 {retry} 次纠错" in request.system_prompt and arguments_raw not in request.system_prompt


@pytest.mark.parametrize("retries", [0, 1])
def test_subagent_stops_at_configured_malformed_argument_retry_limit(tmp_path: Path, retries: int) -> None:
    provider = RecoveryProvider(
        [_response_with_tool(arguments={}, arguments_raw="{", parse_error={"message": "invalid"})]
        * (retries + 1)
    )

    with patch.dict(os.environ, {"KEMO_API_KEY": "secret"}, clear=False):
        with pytest.raises(AgentRunError, match=f"已重试 {retries}/{retries} 次"):
            _runner(provider, tmp_path, retries=retries).run(
                "history_summary",
                _history_summary_input(),
                structured_output_tool=True,
                max_tokens=512,
            )

    assert len(provider.requests) == retries + 1
