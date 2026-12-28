"""Provider tool-argument parsing shared by compatibility transports."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


MISSING = object()
_MAX_RAW_ARGUMENTS = 1024 * 1024
_MAX_ARGUMENT_DEPTH = 64
_MAX_ARGUMENT_NODES = 4096


class _ArgumentLimitError(ValueError):
    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class _DuplicateKeyError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ParsedToolArguments:
    arguments: dict[str, Any]
    arguments_raw: str | None
    parse_error: dict[str, Any] | None


def _validate_argument_value(
    value: Any,
    *,
    depth: int = 0,
    state: list[int] | None = None,
    active: set[int] | None = None,
) -> None:
    counters = state if state is not None else [0]
    active_ids = active if active is not None else set()
    if depth > _MAX_ARGUMENT_DEPTH:
        raise _ArgumentLimitError("arguments_too_complex", "工具参数嵌套层级超过上限")
    counters[0] += 1
    if counters[0] > _MAX_ARGUMENT_NODES:
        raise _ArgumentLimitError("arguments_too_complex", "工具参数节点数量超过上限")
    if isinstance(value, (dict, list)):
        identity = id(value)
        if identity in active_ids:
            raise _ArgumentLimitError("invalid_arguments_type", "工具参数包含循环引用")
        active_ids.add(identity)
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise _ArgumentLimitError(
                    "invalid_arguments_type", "工具参数对象的键必须是字符串"
                )
            _validate_argument_value(
                item,
                depth=depth + 1,
                state=counters,
                active=active_ids,
            )
        active_ids.remove(id(value))
        return
    if isinstance(value, list):
        for item in value:
            _validate_argument_value(
                item,
                depth=depth + 1,
                state=counters,
                active=active_ids,
            )
        active_ids.remove(id(value))
        return
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if math.isfinite(value):
            return
        raise _ArgumentLimitError("non_finite_number", "工具参数不能包含 NaN/Infinity")
    raise _ArgumentLimitError("invalid_arguments_type", "工具参数包含非 JSON 类型")


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError(f"duplicate key: {key}")
        result[key] = value
    return result


def _reject_non_finite(value: str) -> Any:
    raise _ArgumentLimitError("non_finite_number", f"工具参数包含非有限数值: {value}")


def bounded_json_length(value: Any, *, limit: int = _MAX_RAW_ARGUMENTS) -> int:
    """Return exact UTF-8 JSON bytes or ``limit + 1`` within complexity limits."""

    try:
        _validate_argument_value(value)
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return limit + 1
    return len(encoded) if len(encoded) <= limit else limit + 1


def _limit_error(kind: str, message: str) -> dict[str, Any]:
    return {"kind": kind, "message": message}


def _raw_json_nesting_exceeds(raw: str, *, limit: int) -> bool:
    """Detect excessive JSON container nesting without invoking the JSON parser."""

    depth = 0
    in_string = False
    escaped = False
    for char in raw:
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


def parse_tool_arguments(value: Any = MISSING) -> ParsedToolArguments:
    if value is MISSING:
        return ParsedToolArguments(
            {},
            None,
            {"kind": "missing_arguments", "message": "工具参数字段缺失"},
        )
    if isinstance(value, Mapping):
        arguments = dict(value)
        try:
            _validate_argument_value(arguments)
            arguments_raw = json.dumps(
                arguments,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        except _ArgumentLimitError as exc:
            return ParsedToolArguments(
                {},
                None,
                _limit_error(exc.kind, str(exc)),
            )
        except (TypeError, ValueError, RecursionError):
            return ParsedToolArguments(
                {},
                None,
                _limit_error("invalid_arguments_type", "工具参数对象无法安全序列化"),
            )
        if len(arguments_raw.encode("utf-8")) > _MAX_RAW_ARGUMENTS:
            return ParsedToolArguments(
                {}, None, _limit_error("arguments_too_large", "工具参数原始内容超过大小上限")
            )
        return ParsedToolArguments(
            arguments,
            arguments_raw,
            None,
        )
    if isinstance(value, str):
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError:
            return ParsedToolArguments(
                {}, None, _limit_error("invalid_arguments_type", "工具参数字符串不是有效 UTF-8"),
            )
        if size > _MAX_RAW_ARGUMENTS:
            return ParsedToolArguments(
                {},
                None,
                _limit_error("arguments_too_large", "工具参数原始内容超过大小上限"),
            )
        raw = value
        if not raw.strip():
            return ParsedToolArguments(
                {}, raw, {"kind": "empty_arguments", "message": "工具参数字段为空"}
            )
    elif value is None:
        return ParsedToolArguments(
            {}, None, {"kind": "invalid_arguments_type", "message": "工具参数字段类型无效"}
        )
    else:
        return ParsedToolArguments(
            {}, None, _limit_error("invalid_arguments_type", "工具参数字段类型无效")
        )
    if _raw_json_nesting_exceeds(raw, limit=_MAX_ARGUMENT_DEPTH):
        return ParsedToolArguments(
            {},
            raw,
            _limit_error("invalid_json", "工具参数 JSON 嵌套层级超过解析上限"),
        )
    try:
        parsed = json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_non_finite,
        )
    except _DuplicateKeyError:
        return ParsedToolArguments(
            {}, raw, _limit_error("duplicate_key", "工具参数 JSON 包含重复键")
        )
    except _ArgumentLimitError as exc:
        return ParsedToolArguments({}, raw, _limit_error(exc.kind, str(exc)))
    except (json.JSONDecodeError, RecursionError) as exc:
        if isinstance(exc, RecursionError):
            return ParsedToolArguments(
                {},
                raw,
                _limit_error("invalid_json", "工具参数 JSON 嵌套层级超过解析上限"),
            )
        return ParsedToolArguments(
            {},
            raw,
            {
                "kind": "invalid_json",
                "message": "工具参数 JSON 解析失败",
                **({"syntax": "invalid_escape"} if exc.msg == r"Invalid \escape" else {}),
                "line": exc.lineno,
                "column": exc.colno,
                "position": exc.pos,
            },
        )
    if not isinstance(parsed, dict):
        return ParsedToolArguments(
            {}, raw, {"kind": "non_object", "message": "工具参数 JSON 根节点必须是对象"}
        )
    try:
        _validate_argument_value(parsed)
    except _ArgumentLimitError as exc:
        return ParsedToolArguments(
            {},
            raw,
            _limit_error(exc.kind, str(exc)),
        )
    return ParsedToolArguments(parsed, raw, None)


def matches_tool_type(value: Any, expected: Any) -> bool:
    expected_types = expected if isinstance(expected, list) else [expected]
    for item in expected_types:
        if item == "object" and isinstance(value, dict):
            return True
        if item == "array" and isinstance(value, list):
            return True
        if item == "string" and isinstance(value, str):
            return True
        if item == "integer" and isinstance(value, int) and not isinstance(value, bool):
            return True
        if item == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
            return True
        if item == "boolean" and isinstance(value, bool):
            return True
        if item == "null" and value is None:
            return True
    return expected is None


_COERCE_KEY = "x-kemo-coerce-from-string"


def _declared_coercion(field: str, value: str, rule: Mapping[str, Any]) -> Any:
    """Only coerce when the schema itself opts in via x-kemo-coerce-from-string."""
    del field
    if rule.get(_COERCE_KEY) is not True:
        return value
    expected = rule.get("type")
    types = expected if isinstance(expected, list) else [expected]
    if "boolean" in types and value in ("true", "false"):
        return value == "true"
    if not any(item in ("integer", "number") for item in types):
        return value
    if not value or len(value) > 15 or not value.isascii():
        return value
    if value.startswith(("0", "-", "+")) and value != "0":
        return value
    if value.count(".") > 1:
        return value
    whole, dot, fraction = value.partition(".")
    if not whole.isdecimal() or (dot and (not fraction or not fraction.isdecimal())):
        return value
    try:
        number = json.loads(value)
    except ValueError:
        return value
    if not matches_tool_type(number, expected):
        return value
    return number


def normalize_tool_arguments(
    call: Any, schema: Mapping[str, Any], definition: Any = None,
) -> None:
    """Repair declared controls before validation; the original wire JSON stays intact."""
    if getattr(call, "parse_error", None) is not None or not isinstance(call.arguments, dict):
        return
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return
    changes = {}
    action = str(call.arguments.get("action") or "") if isinstance(call.arguments.get("action"), str) else ""
    for field, value in call.arguments.items():
        rule = properties.get(field)
        if not isinstance(value, str) or not isinstance(rule, dict):
            continue
        fixed = _declared_coercion(field, value, rule)
        if fixed == value and _COERCE_KEY not in rule:
            from run.tools.legacy import legacy_coerce_control

            fixed = legacy_coerce_control(str(call.name), field, value, rule, action)
        if not isinstance(fixed, str):
            changes[field] = fixed
    if not changes:
        pass
    else:
        raw = getattr(call, "arguments_raw", None)
        if raw is not None:
            parsed = parse_tool_arguments(raw)
            if parsed.parse_error or parsed.arguments != call.arguments:
                changes = {}
        if changes:
            call.arguments = {**call.arguments, **changes}
    if definition is not None:
        from run.tools.normalize import normalize_call_arguments

        normalize_call_arguments(call, schema, definition)


def is_subagent_status(call: Any) -> bool:
    return (call.name == "subagent_dispatch" and isinstance(call.arguments, dict)
            and call.arguments.get("action") == "status" and not getattr(call, "parse_error", None))


__all__ = [
    "MISSING",
    "ParsedToolArguments",
    "bounded_json_length",
    "parse_tool_arguments",
    "normalize_tool_arguments",
    "matches_tool_type",
    "is_subagent_status",
]
