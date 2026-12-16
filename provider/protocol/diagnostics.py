"""Safe diagnostic contracts for untrusted Provider payloads.

Raw tool arguments are execution-time data.  They must never cross into
runtime errors, SSE metadata, logs, history, or other durable diagnostics.
"""

from __future__ import annotations

import json
import re
from typing import Any

from provider.tool_arguments import bounded_json_length, parse_tool_arguments


_MAX_INVALID_TOOL_CALLS = 32
_MAX_IDENTIFIER_CHARS = 160
_MAX_PROVIDER_MESSAGE_CHARS = 320
_MAX_PROVIDER_BODY_CHARS = 8192
_MAX_DIAGNOSTIC_STRING_CHARS = 2048
_MAX_DIAGNOSTIC_DEPTH = 32
_MAX_DIAGNOSTIC_NODES = 2048
_MAX_DIAGNOSTIC_COLLECTION_ITEMS = 512
_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.:/-]+$")
_SAFE_FINISH_REASON_RE = re.compile(r"^[a-z0-9_.:-]{1,64}$")
_SAFE_ARGUMENT_PATH_RE = re.compile(r"arguments(?:\.[A-Za-z_][A-Za-z0-9_-]*|\[[0-9]{1,6}\])*")
_SCHEMA_PATH_ERROR_KINDS = frozenset({"type", "enum", "minimum", "maximum", "min_length", "max_length"})
_NON_RETRYABLE_INCOMPLETE_REASONS = frozenset(
    {
        "cancel",
        "cancelled",
        "canceled",
        "content_filter",
        "content_filtered",
        "length",
        "max_completion_tokens",
        "max_output_length",
        "max_output_tokens",
        "max_tokens",
        "output_truncated",
        "policy_violation",
        "safety",
        "safety_filter",
        "user_cancelled",
    }
)
_OUTPUT_TRUNCATION_MARKERS = frozenset(
    {
        "length",
        "max_completion_tokens",
        "max_output_length",
        "max_output_tokens",
        "max_tokens",
        "output_truncated",
    }
)
_NON_RETRYABLE_INCOMPLETE_CATEGORIES = frozenset(
    {
        "auth_error",
        "authorization_error",
        "capability_error",
        "cancelled",
        "content_filter",
        "content_filtered",
        "context_length_exceeded",
        "gateway_protocol_error",
        "idempotency_conflict",
        "invalid_request",
        "output_truncated",
        "protocol_error",
        "request_validation_error",
        "validation_error",
    }
)
_NON_RETRYABLE_INCOMPLETE_CODES = frozenset(
    {
        "bad_request",
        "context_length_exceeded",
        "forbidden",
        "idempotency_conflict",
        "invalid_api_key",
        "invalid_argument",
        "invalid_request",
        "not_found",
        "request_too_large",
        "unauthorized",
    }
)
_RETRYABLE_INCOMPLETE_REASONS = frozenset(
    {
        "connection_error",
        "empty_output",
        "gateway_error",
        "network_error",
        "provider_timeout",
        "stream_interrupted",
        "timeout",
        "transport_error",
        "upstream_error",
    }
)
_RETRYABLE_INCOMPLETE_CATEGORIES = frozenset(
    {
        "connection_error",
        "gateway_error",
        "network_error",
        "provider_incomplete",
        "timeout",
        "transport_error",
        "upstream_error",
    }
)
_NON_RETRYABLE_PROVIDER_STATUSES = frozenset({400, 401, 403, 404, 409, 422})
_RETRYABLE_PROVIDER_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "authorization_token",
        "auth_token",
        "cookie",
        "credential",
        "credentials",
        "client_secret",
        "id_token",
        "password",
        "passwd",
        "private_key",
        "refresh_token",
        "secret",
        "secret_key",
        "session_token",
        "access_token",
        "token",
    }
)
_SENSITIVE_SUFFIXES = (
    "_api_key",
    "_authorization",
    "_authorization_token",
    "_auth_token",
    "_cookie",
    "_credential",
    "_credentials",
    "_password",
    "_private_key",
    "_refresh_token",
    "_secret",
    "_secret_key",
    "_session_token",
    "_access_token",
    "_id_token",
    "_client_secret",
)
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [^-\r\n]*PRIVATE KEY-----.*?(?:-----END [^-\r\n]*PRIVATE KEY-----|$)",
    re.IGNORECASE | re.DOTALL,
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_URL_CREDENTIAL_RE = re.compile(r"(?i)(https?://)([^\s/@:]+):([^\s/@]+)@")
_ASSIGNMENT_RE = re.compile(
    r"(?i)(['\"]?)(api[_-]?key|authorization(?:[_-]?token)?|auth[_-]?token|"
    r"cookie|credential|password|passwd|private[_-]?key|refresh[_-]?token|"
    r"secret(?:[_-]?key)?|session[_-]?token|access[_-]?token|id[_-]?token|"
    r"client[_-]?secret|token)\1"
    r"(\s*[:=]\s*)([^\s,;}&]+)"
)


def _normalize_key(value: Any) -> str:
    text = str(value or "").strip()
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    return text.casefold().replace("-", "_").replace(" ", "_")


def _has_excessive_json_nesting(value: str, *, limit: int = _MAX_DIAGNOSTIC_DEPTH) -> bool:
    depth = 0
    in_string = False
    escaped = False
    for char in value:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > limit:
                return True
        elif char in "]}":
            depth = max(0, depth - 1)
    return False


def redact_diagnostic_text(value: Any) -> str:
    """Redact credential-shaped material from non-executable diagnostics."""

    text = str(value or "")
    text = _PRIVATE_KEY_RE.sub("[provider-secret-redacted]", text)
    text = _BEARER_RE.sub("Bearer ***", text)
    text = _URL_CREDENTIAL_RE.sub(r"\1***:***@", text)
    return _ASSIGNMENT_RE.sub(r"\1\2\1\3***", text)


def _has_embedded_json(value: str) -> bool:
    compact = value.lstrip()
    if _has_excessive_json_nesting(compact):
        return True
    decoder = json.JSONDecoder()
    for index, marker in enumerate(compact):
        if marker not in "[{":
            continue
        try:
            parsed, _ = decoder.raw_decode(compact[index:])
        except RecursionError:
            return True
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(parsed, (dict, list)):
            return True
    return False


def _bounded_diagnostic_text(
    value: Any,
    *,
    state: dict[str, int],
    limit: int,
) -> tuple[str, bool]:
    text = str(value or "")
    remaining = max(0, _MAX_PROVIDER_BODY_CHARS - state.get("chars", 0))
    allowed = min(len(text), max(0, int(limit)), remaining)
    state["chars"] = state.get("chars", 0) + allowed
    return text[:allowed], len(text) > allowed


def safe_provider_message(
    value: Any,
    fallback: str,
    *,
    _state: dict[str, int] | None = None,
) -> str:
    """Keep a useful Provider message without echoing a raw payload."""

    # Structured Provider values are payloads, not human-readable messages.
    # Treat them as opaque so their repr cannot bypass the string redaction
    # rules below (for example, ``{"password": "..."}``).
    if isinstance(value, (dict, list, tuple, set)):
        return fallback
    state = _state if _state is not None else {"chars": 0}
    bounded_raw_text, truncated = _bounded_diagnostic_text(
        value,
        state=state,
        limit=_MAX_PROVIDER_BODY_CHARS,
    )
    bounded_raw_text = bounded_raw_text.strip()
    if bounded_raw_text and _has_embedded_json(bounded_raw_text):
        return fallback
    text = redact_diagnostic_text(bounded_raw_text).strip()
    if not text:
        return fallback
    compact = text.lstrip()
    if _has_embedded_json(compact):
        return fallback
    lowered = compact.casefold()
    if (
        '"arguments"' in lowered
        or "'arguments'" in lowered
        or '"tool_calls"' in lowered
        or re.search(r"\barguments\s*[:=]", lowered)
    ):
        return fallback
    if truncated and len(text) < _MAX_PROVIDER_MESSAGE_CHARS:
        text += "…(诊断内容已截断)"
    return text[:_MAX_PROVIDER_MESSAGE_CHARS]


def _safe_identifier(value: Any) -> str:
    text = str(value or "").strip()[:_MAX_IDENTIFIER_CHARS]
    if not text or not _SAFE_IDENTIFIER_RE.fullmatch(text):
        return ""
    return text


def _safe_nonnegative_int(value: Any, *, maximum: int) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed < 0:
        return None
    return min(parsed, maximum)


def incomplete_retry_metadata(
    value: Any,
    *,
    fallback_retryable: bool | None = None,
    fallback_category: Any = "",
    fallback_code: Any = "",
    fallback_status_code: Any = None,
    allow_output_truncated_retry: bool = False,
) -> dict[str, Any]:
    """Project extensible incomplete details into one safe retry decision.

    Output limits, policy filters and cancellation are deterministic for an
    unchanged request and therefore override an erroneous ``retryable=true``,
    unless a caller explicitly permits bounded output-truncation recovery.
    Unknown incomplete reasons keep the runtime's historical bounded-retry
    behaviour unless an enclosing structured Provider error declares a
    fallback decision.
    """

    if not isinstance(value, dict) and hasattr(value, "model_dump"):
        try:
            value = value.model_dump(mode="json")
        except Exception:
            value = {}
    source = value if isinstance(value, dict) else {}
    # Kemo 2.0 keeps implementation/provider diagnostics under the typed
    # ``details`` member.  Retry classification still needs to inspect the
    # bounded compatibility keys (finish_reason/category/retryable/etc.);
    # merge them for decision making without exposing the nested payload.
    nested = source.get("details")
    if isinstance(nested, dict):
        merged = dict(nested)
        merged.update(source)
        source = merged
    reason = _safe_identifier(source.get("reason")).casefold() or "incomplete"
    finish_reason = _safe_identifier(source.get("finish_reason")).casefold()
    declared_category = _safe_identifier(
        source.get("category") or source.get("type")
    ).casefold()
    fallback_category_name = _safe_identifier(fallback_category).casefold()
    category = declared_category or fallback_category_name
    fallback_error_code = _safe_identifier(fallback_code).casefold()
    status_code = None
    for key in ("status_code", "provider_status"):
        status_code = _safe_nonnegative_int(source.get(key), maximum=999)
        if status_code is not None:
            break
    fallback_status = _safe_nonnegative_int(fallback_status_code, maximum=999)
    if status_code is None:
        status_code = fallback_status
    retry_after_ms = _safe_nonnegative_int(
        source.get("retry_after_ms"),
        maximum=120_000,
    )

    output_truncated = (
        reason == "output_truncated"
        or (
            reason in {"incomplete", "other"}
            and finish_reason in _OUTPUT_TRUNCATION_MARKERS
        )
    )
    retrying_truncation = allow_output_truncated_retry and output_truncated
    deterministic = (
        (
            reason in _NON_RETRYABLE_INCOMPLETE_REASONS
            and not (retrying_truncation and reason in _OUTPUT_TRUNCATION_MARKERS)
        )
        or (
            finish_reason in _NON_RETRYABLE_INCOMPLETE_REASONS
            and not (retrying_truncation and finish_reason in _OUTPUT_TRUNCATION_MARKERS)
        )
        or (
            declared_category in _NON_RETRYABLE_INCOMPLETE_CATEGORIES
            and not (retrying_truncation and declared_category == "output_truncated")
        )
    )
    deterministic_fallback = (
        fallback_status in _NON_RETRYABLE_PROVIDER_STATUSES
        or (
            fallback_category_name in _NON_RETRYABLE_INCOMPLETE_CATEGORIES
            and not (
                retrying_truncation
                and fallback_category_name == "output_truncated"
            )
        )
        or fallback_error_code in _NON_RETRYABLE_INCOMPLETE_CODES
    )
    declared = source.get("retryable")
    if deterministic or deterministic_fallback or fallback_retryable is False:
        retryable = False
    elif isinstance(declared, bool):
        retryable = declared
    elif isinstance(fallback_retryable, bool):
        retryable = fallback_retryable
    elif status_code in _RETRYABLE_PROVIDER_STATUSES:
        retryable = True
    elif (
        reason in _RETRYABLE_INCOMPLETE_REASONS
        or category in _RETRYABLE_INCOMPLETE_CATEGORIES
    ):
        retryable = True
    else:
        retryable = True

    result: dict[str, Any] = {
        "reason": reason,
        "retryable": retryable,
    }
    if category:
        result["category"] = category
    if status_code is not None:
        result["status_code"] = status_code
    if retry_after_ms is not None:
        result["retry_after_ms"] = retry_after_ms
    return result


def safe_parse_error(value: Any, *, raw_arguments: Any = None) -> dict[str, Any]:
    """Keep only known syntax diagnostics and positions, never argument values."""

    kind_messages = {
        "missing_arguments": "工具参数字段缺失",
        "empty_arguments": "工具参数字段为空",
        "invalid_arguments_type": "工具参数字段类型无效",
        "non_object": "工具参数 JSON 根节点必须是对象",
        "arguments_too_large": "工具参数超过安全大小或复杂度上限",
        "invalid_json": "工具参数 JSON 解析失败",
        "duplicate_key": "工具参数 JSON 含重复键",
        "non_finite_number": "工具参数含非有限数值",
        "arguments_too_complex": "工具参数超过复杂度上限",
    }
    result: dict[str, Any] = {
        "kind": "invalid_json",
        "message": kind_messages["invalid_json"],
    }
    if not isinstance(value, dict):
        return result
    kind = str(value.get("kind") or "").strip().casefold()
    if kind in kind_messages:
        result["kind"] = kind
        result["message"] = kind_messages[kind]
    if kind == "invalid_json":
        if value.get("syntax") != "invalid_escape" and isinstance(raw_arguments, str):
            parsed = parse_tool_arguments(raw_arguments).parse_error
            if parsed and parsed.get("syntax") == "invalid_escape":
                value = parsed
        if value.get("syntax") == "invalid_escape":
            result["syntax"] = "invalid_escape"
            result["message"] += "：字符串包含无效的反斜杠转义"
    aliases = (
        (("line", "lineno"), "line"),
        (("column", "colno"), "column"),
        (("position", "pos"), "position"),
    )
    for sources, target in aliases:
        for source in sources:
            raw = value.get(source)
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                result[target] = raw
                break
    return result


def tool_arguments_diagnostic(
    raw_arguments: Any = None,
    *,
    diagnostic: Any = None,
) -> dict[str, Any]:
    """Describe omitted arguments without exposing any argument value."""

    if isinstance(raw_arguments, str):
        available = bool(raw_arguments)
        length = len(raw_arguments)
    else:
        source = diagnostic if isinstance(diagnostic, dict) else {}
        available = bool(source.get("available"))
        raw_length = source.get("length")
        length = (
            raw_length
            if isinstance(raw_length, int)
            and not isinstance(raw_length, bool)
            and raw_length >= 0
            else 0
        )
    return {
        "available": available,
        "length": length,
        "content_omitted": True,
        "json_root_expected": "object",
    }


def invalid_tool_call_diagnostic(
    *,
    call_id: Any,
    name: Any,
    raw_arguments: Any = None,
    parse_error: Any = None,
    arguments_diagnostic: Any = None,
) -> dict[str, Any]:
    """Build the allowlisted diagnostic for one malformed tool call."""

    result: dict[str, Any] = {
        "parse_error": safe_parse_error(parse_error, raw_arguments=raw_arguments),
        "arguments_diagnostic": tool_arguments_diagnostic(
            raw_arguments,
            diagnostic=arguments_diagnostic,
        ),
    }
    safe_call_id = _safe_identifier(call_id)
    safe_name = _safe_identifier(name)
    if safe_call_id:
        result["call_id"] = safe_call_id
    if safe_name:
        result["name"] = safe_name
    return result


def safe_invalid_tool_details(value: Any) -> dict[str, Any]:
    """Allowlist an untrusted invalid-tool-arguments detail object."""

    source = value if isinstance(value, dict) else {}
    result: dict[str, Any] = {"reason": "invalid_tool_arguments"}
    finish_reason = str(source.get("finish_reason") or "").strip().casefold()
    if _SAFE_FINISH_REASON_RE.fullmatch(finish_reason):
        result["finish_reason"] = finish_reason
    invalid_calls = source.get("invalid_tool_calls")
    if invalid_calls is None and isinstance(source.get("details"), dict):
        invalid_calls = source["details"].get("invalid_tool_calls")
    safe_calls: list[dict[str, Any]] = []
    if isinstance(invalid_calls, list):
        for item in invalid_calls[:_MAX_INVALID_TOOL_CALLS]:
            if not isinstance(item, dict):
                continue
            call = invalid_tool_call_diagnostic(
                call_id=item.get("call_id"),
                name=item.get("name") or item.get("tool_name"),
                raw_arguments=(checked_492 if isinstance(checked_492 := item.get("arguments_raw"), str) else item.get("raw_arguments")),
                parse_error=item.get("parse_error"),
                arguments_diagnostic=item.get("arguments_diagnostic"),
            )
            validation = item.get("validation_error")
            if isinstance(validation, dict):
                errors = validation.get("errors")
                fields = []
                for error in errors[:8] if isinstance(errors, list) else ():
                    if not isinstance(error, dict):
                        continue
                    kind, path = error.get("kind"), error.get("path")
                    if (isinstance(kind, str) and kind in _SCHEMA_PATH_ERROR_KINDS
                            and isinstance(path, str) and len(path) <= _MAX_IDENTIFIER_CHARS
                            and _SAFE_ARGUMENT_PATH_RE.fullmatch(path)
                            and redact_diagnostic_text(path) == path):
                        fields.append({"kind": kind, "path": path})
                # A second sanitization must not turn a schema rejection into a parse failure.
                kind = validation.get("kind")
                if fields:
                    call["validation_error"] = {"errors": fields}
                elif kind in ("unknown_tool", "temporarily_unavailable", "arguments_not_object",
                              "missing_required", "additional_properties"):
                    call["validation_error"] = {"kind": kind}
                elif isinstance(errors, list) and errors and isinstance(errors[0], dict) and (
                    errors[0].get("kind") in ("missing_required", "additional_properties")
                ):
                    call["validation_error"] = {"kind": errors[0]["kind"]}
                else:
                    call["validation_error"] = {"kind": "schema"}
            if item.get("parse_error") is None:
                call.pop("parse_error", None)
                call.setdefault("validation_error", {"kind": "schema"})
            safe_calls.append(call)
    if safe_calls:
        result["invalid_tool_calls"] = safe_calls
    return result


def _is_sensitive_key(value: Any) -> bool:
    key = _normalize_key(value)
    return key in _SENSITIVE_KEYS or any(key.endswith(suffix) for suffix in _SENSITIVE_SUFFIXES)


def sanitize_provider_diagnostic(
    value: Any,
    *,
    key: str = "",
    _depth: int = 0,
    _state: dict[str, int] | None = None,
    _seen: set[int] | None = None,
) -> Any:
    """Remove execution data and credentials from a Provider diagnostic tree."""

    state = _state if _state is not None else {"nodes": 0, "chars": 0}
    seen = _seen if _seen is not None else set()
    normalized_key = _normalize_key(key)
    if _is_sensitive_key(normalized_key):
        return "***"
    state["nodes"] = state.get("nodes", 0) + 1
    if _depth > _MAX_DIAGNOSTIC_DEPTH or state["nodes"] > _MAX_DIAGNOSTIC_NODES:
        return {
            "content_omitted": True,
            "reason": "diagnostic_limit",
        }
    if isinstance(value, (dict, list, tuple)):
        identity = id(value)
        if identity in seen:
            return {
                "content_omitted": True,
                "reason": "diagnostic_cycle",
            }
        seen.add(identity)
    if normalized_key == "parse_error":
        return safe_parse_error(value)
    if normalized_key == "incomplete_details" and isinstance(value, dict):
        if str(value.get("reason") or "").strip().casefold() == "invalid_tool_arguments":
            return safe_invalid_tool_details(value)
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for index, (item_key, item_value) in enumerate(value.items()):
            if index >= _MAX_DIAGNOSTIC_COLLECTION_ITEMS:
                result["_omitted_items"] = {
                    "reason": "diagnostic_limit",
                    "max_items": _MAX_DIAGNOSTIC_COLLECTION_ITEMS,
                }
                break
            item_name = str(item_key)[:_MAX_IDENTIFIER_CHARS]
            normalized_item = _normalize_key(item_name)
            if normalized_item == "arguments_diagnostic":
                if "arguments_diagnostic" not in result:
                    result["arguments_diagnostic"] = tool_arguments_diagnostic(
                        diagnostic=item_value,
                    )
                continue
            if normalized_item in {"message", "detail"} and isinstance(item_value, str):
                result[item_name] = safe_provider_message(
                    item_value,
                    "Provider 错误信息已省略",
                    _state=state,
                )
                continue
            if normalized_item in {"arguments", "arguments_raw", "raw_arguments"}:
                existing = result.get("arguments_diagnostic")
                raw = item_value if isinstance(item_value, str) else None
                if raw is None:
                    estimated_length = bounded_json_length(item_value)
                    existing = {
                        **(existing if isinstance(existing, dict) else {}),
                        "available": True,
                        "length": estimated_length,
                    }
                result["arguments_diagnostic"] = tool_arguments_diagnostic(
                    raw,
                    diagnostic=existing,
                )
                continue
            result[item_name] = sanitize_provider_diagnostic(
                item_value,
                key=item_name,
                _depth=_depth + 1,
                _state=state,
                _seen=seen,
            )
        return result
    if isinstance(value, list):
        list_result = []
        for index, item in enumerate(value):
            if index >= _MAX_DIAGNOSTIC_COLLECTION_ITEMS:
                list_result.append(
                    {
                        "_omitted_items": {
                            "reason": "diagnostic_limit",
                            "max_items": _MAX_DIAGNOSTIC_COLLECTION_ITEMS,
                        }
                    }
                )
                break
            list_result.append(
                sanitize_provider_diagnostic(
                    item,
                    _depth=_depth + 1,
                    _state=state,
                    _seen=seen,
                )
            )
        return list_result
    if isinstance(value, tuple):
        return sanitize_provider_diagnostic(
            list(value)[:_MAX_DIAGNOSTIC_COLLECTION_ITEMS],
            _depth=_depth,
            _state=state,
            _seen=seen,
        )
    if isinstance(value, str):
        bounded, truncated = _bounded_diagnostic_text(
            value,
            state=state,
            limit=_MAX_DIAGNOSTIC_STRING_CHARS,
        )
        redacted = redact_diagnostic_text(bounded)
        return (
            redacted + "…(诊断内容已截断)"
            if truncated
            else redacted
        )
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return {
        "content_omitted": True,
        "reason": "unsupported_diagnostic_type",
        "payload_type": type(value).__name__,
    }


def safe_provider_body(value: Any) -> Any:
    """Return a bounded Provider error body without retaining raw payload text.

    Provider responses are untrusted and may contain tool arguments, cookies, or
    other credentials.  Keep structured error fields when they are small enough,
    but replace raw bytes/text with length-only metadata and summarize oversized
    structures.  This is intended for ``ProviderError.body`` diagnostics, not for
    the request/response data needed to execute a valid tool call.
    """

    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {
            "content_omitted": True,
            "payload_type": "bytes",
            "payload_length": len(value),
        }
    if isinstance(value, str):
        return {
            "content_omitted": True,
            "payload_type": "text",
            "payload_length": len(value),
        }

    try:
        sanitized = sanitize_provider_diagnostic(value)
    except (TypeError, ValueError, RecursionError):
        return {
            "content_omitted": True,
            "payload_type": type(value).__name__,
            "reason": "diagnostic_limit",
        }
    try:
        encoded = json.dumps(
            sanitized,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError, RecursionError):
        return {
            "content_omitted": True,
            "payload_type": type(value).__name__,
        }
    if len(encoded) > _MAX_PROVIDER_BODY_CHARS:
        payload_type = "object" if isinstance(value, dict) else (
            "array" if isinstance(value, list) else type(value).__name__
        )
        return {
            "content_omitted": True,
            "payload_type": payload_type,
            "payload_length": len(encoded),
        }
    return sanitized


__all__ = [
    "incomplete_retry_metadata",
    "invalid_tool_call_diagnostic",
    "redact_diagnostic_text",
    "safe_invalid_tool_details",
    "safe_provider_message",
    "safe_provider_body",
    "safe_parse_error",
    "sanitize_provider_diagnostic",
    "tool_arguments_diagnostic",
]
