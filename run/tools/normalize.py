"""Schema-driven argument normalization shared by execution and Provider recovery."""

from __future__ import annotations

import copy
import json
from typing import Any, Mapping

from run.tools.contracts import ToolAnnotations


COERCE_KEY = "x-kemo-coerce-from-string"


def _expected_types(rule: Mapping[str, Any]) -> list[str]:
    expected = rule.get("type")
    if isinstance(expected, str):
        return [expected]
    if isinstance(expected, list):
        return [str(item) for item in expected]
    return []


def _decimal_text(value: str) -> bool:
    if not value or len(value) > 15 or not value.isascii():
        return False
    if value in {"0", "1", "2", "3", "4", "5", "6", "7", "8", "9"}:
        return True
    if value.startswith("0") or value.startswith(("-", "+")):
        return False
    if value.count(".") > 1:
        return False
    whole, dot, fraction = value.partition(".")
    if not whole.isdecimal():
        return False
    return (not dot) or (bool(fraction) and fraction.isdecimal())


def coerce_value(field: str, value: Any, rule: Mapping[str, Any]) -> Any:
    """Convert only values whose schema explicitly opts into string coercion."""
    if not isinstance(value, str) or rule.get(COERCE_KEY) is not True:
        return value
    expected = _expected_types(rule)
    if "boolean" in expected and value in {"true", "false"}:
        return value == "true"
    if not any(item in {"integer", "number"} for item in expected):
        return value
    if not _decimal_text(value):
        return value
    try:
        number = json.loads(value)
    except ValueError:
        return value
    if "integer" in expected and "number" not in expected:
        if isinstance(number, int) and not isinstance(number, bool):
            return number
        return value
    if isinstance(number, (int, float)) and not isinstance(number, bool):
        return number
    return value


def _apply_defaults(schema: Mapping[str, Any], value: Any) -> Any:
    if not isinstance(value, dict) or not isinstance(schema, Mapping):
        return value
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return value
    result = dict(value)
    for name, rule in properties.items():
        if not isinstance(rule, Mapping):
            continue
        if name not in result and "default" in rule:
            result[name] = copy.deepcopy(rule["default"])
        elif name in result and isinstance(result[name], dict):
            result[name] = _apply_defaults(rule, result[name])
    return result


def normalize_arguments(
    definition: Any,
    arguments: Mapping[str, Any],
    *,
    coerce: bool = True,
    fill_defaults: bool | None = None,
) -> dict[str, Any]:
    """Return normalized arguments without mutating the caller's mapping."""
    if not isinstance(arguments, Mapping):
        return dict(arguments) if isinstance(arguments, dict) else arguments
    schema = getattr(definition, "input_schema", None) or {}
    properties = schema.get("properties") if isinstance(schema, Mapping) else None
    result = dict(arguments)
    if coerce and isinstance(properties, Mapping):
        legacy_style = bool(
            definition is not None
            and (getattr(definition, "legacy", False) or not getattr(definition, "operation", ""))
        )
        action = str(arguments.get("action") or "") if isinstance(arguments.get("action"), str) else ""
        for field, value in list(result.items()):
            rule = properties.get(field)
            if isinstance(rule, Mapping):
                if legacy_style:
                    from run.tools.legacy import legacy_coerce_control

                    result[field] = legacy_coerce_control(
                        str(getattr(definition, "name", "")), str(field), value, rule, action,
                    )
                else:
                    result[field] = coerce_value(str(field), value, rule)
    should_fill = (
        fill_defaults
        if fill_defaults is not None
        else bool(getattr(definition, "operation", "") and not getattr(definition, "legacy", False))
    )
    if should_fill:
        result = _apply_defaults(schema, result)
    return result


def normalize_call_arguments(call: Any, schema: Mapping[str, Any], definition: Any = None) -> None:
    """Normalize one Provider call before validation; wire JSON stays untouched."""
    if getattr(call, "parse_error", None) is not None or not isinstance(call.arguments, dict):
        return
    properties = schema.get("properties") if isinstance(schema, Mapping) else None
    if not isinstance(properties, Mapping):
        return
    changes: dict[str, Any] = {}
    legacy_style = bool(
        definition is not None
        and (getattr(definition, "legacy", False) or not getattr(definition, "operation", ""))
    )
    legacy_name = str(getattr(definition, "name", "")) if legacy_style else ""
    action = str(call.arguments.get("action") or "") if isinstance(call.arguments.get("action"), str) else ""
    for field, value in call.arguments.items():
        rule = properties.get(field)
        if not isinstance(rule, Mapping):
            continue
        if legacy_name:
            from run.tools.legacy import legacy_coerce_control

            fixed = legacy_coerce_control(legacy_name, str(field), value, rule, action)
        else:
            fixed = coerce_value(str(field), value, rule)
        if fixed is not value and not (isinstance(fixed, str) and isinstance(value, str)):
            changes[field] = fixed
        elif fixed != value:
            changes[field] = fixed
    if changes:
        raw = getattr(call, "arguments_raw", None)
        if raw is not None:
            from provider.tool_arguments import parse_tool_arguments

            parsed = parse_tool_arguments(raw)
            if parsed.parse_error or parsed.arguments != call.arguments:
                changes = {}
        if changes:
            call.arguments = {**call.arguments, **changes}
    should_fill = bool(
        definition is not None
        and getattr(definition, "operation", "")
        and not getattr(definition, "legacy", False)
    )
    if should_fill:
        defaults = _apply_defaults(schema, call.arguments)
        if defaults != call.arguments:
            call.arguments = defaults


def wait_seconds(
    arguments: Mapping[str, Any],
    annotations: ToolAnnotations,
    *,
    default_action: str = "status",
) -> int:
    """Resolve a bounded query wait from descriptor metadata (never by tool name)."""
    action = (
        str(arguments.get(annotations.wait_action_field) or "")
        if annotations.wait_action_field else default_action
    )
    if annotations.wait_action and action != annotations.wait_action:
        raise ValueError(f"{action} 等待的 timeout 必须是 1..60 秒的整数")
    field = annotations.wait_timeout_field
    raw = arguments.get(field)
    if raw is None:
        raw = annotations.wait_default
    maximum = annotations.wait_max
    if type(raw) is not int or not 1 <= raw <= maximum:
        raise ValueError(f"{field} 等待的 timeout 必须是 1..{maximum} 的整数")
    if annotations.wait_timeout_unit == "ms":
        if raw % 1000:
            raise ValueError(f"{field} 必须是 1000 的整数倍")
        seconds = raw // 1000
        if not 1 <= seconds <= 60:
            raise ValueError(f"{field} 等待的 timeout 必须是 1..60 秒")
        return seconds
    return raw
