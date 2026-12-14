"""Tool argument parsing and delta assembly for Chat Completions."""

from __future__ import annotations

import json
from typing import Any

from provider.tool_arguments import parse_tool_arguments


def _parse_arguments(
    value: Any,
) -> tuple[dict[str, Any], str | None, dict[str, Any] | None]:
    parsed = parse_tool_arguments(value)
    return parsed.arguments, parsed.arguments_raw, parsed.parse_error


def _safe_call_index(value: Any, fallback: int) -> int:
    if isinstance(value, (bool, float)):
        return fallback
    if isinstance(value, str) and not value.strip().lstrip("-").isdigit():
        return fallback
    try:
        index = int(value)
    except (TypeError, ValueError):
        return fallback
    return index if index >= 0 else fallback


def _merge_tool_arguments(part: dict[str, Any], value: Any) -> None:
    """Merge standard string fragments and tolerate one complete JSON object."""

    if value is None:
        return
    already_seen = bool(part.get("arguments_seen"))
    part["arguments_seen"] = True
    if isinstance(value, dict):
        # A dict from a compatible endpoint is a complete argument object, not
        # a textual delta.  Keep the first object if the service repeats it.
        if not already_seen:
            part["arguments"] = json.dumps(value, ensure_ascii=False)
            part["arguments_object"] = True
        return
    if part.get("arguments_object"):
        return
    fragment = (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, default=str)
    )
    part["arguments"] = str(part.get("arguments") or "") + fragment
