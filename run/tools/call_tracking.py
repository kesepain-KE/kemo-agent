"""Track consecutive identical calls and failures within one tool loop."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any


def tool_call_signature(name: str, arguments: dict[str, Any]) -> str:
    """Return a stable identity for one tool name and its complete arguments."""

    normalized = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"{name}:{normalized}"


@dataclass(slots=True)
class ConsecutiveIdenticalToolCallTracker:
    """Track uninterrupted requests with the same tool name and arguments."""

    limit: int
    signature: str = ""
    count: int = 0

    def __post_init__(self) -> None:
        if (
            isinstance(self.limit, bool)
            or not isinstance(self.limit, int)
            or self.limit < 1
        ):
            raise ValueError("tools.consecutive_identical_call_limit 必须是正整数")

    def record(self, name: str, arguments: dict[str, Any]) -> int:
        signature = tool_call_signature(name, arguments)
        if signature == self.signature:
            self.count += 1
        else:
            self.signature = signature
            self.count = 1
        return self.count

    def is_blocked(self, count: int) -> bool:
        return count > self.limit

    def next_count(self, name: str, arguments: dict[str, Any]) -> int:
        """Peek before execution; rejected/deduplicated calls must not mutate count."""
        return self.count + 1 if tool_call_signature(name, arguments) == self.signature else 1


@dataclass(slots=True)
class ConsecutiveToolFailureTracker:
    """Track only an uninterrupted failure streak for the same tool."""

    limit: int
    tool_name: str = ""
    count: int = 0
    unavailable: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        if isinstance(self.limit, bool) or self.limit < 1:
            raise ValueError("consecutive_tool_fail_limit 必须是正整数")

    def is_unavailable(self, name: str) -> bool:
        return name in self.unavailable

    def record(self, name: str, *, succeeded: bool) -> int:
        if succeeded:
            self.tool_name = ""
            self.count = 0
            return 0
        if name == self.tool_name:
            self.count += 1
        else:
            self.tool_name = name
            self.count = 1
        if self.count >= self.limit:
            self.unavailable.add(name)
        return self.count

    def record_result(self, name: str, payload: dict[str, Any], *, oversized: bool) -> int:
        error = payload.get("error")
        if payload.get("ok") is True or oversized:
            return self.record(name, succeeded=True)
        if isinstance(error, dict) and not error.get("still_running"):
            category = error.get("category")
            if name == "shell" and category == "shell_command_exit":
                return self.record(name, succeeded=True)
            # A refusal is a failed request, not a failed executor. Keep prior
            # execution failures intact; only a successful call clears them.
            if (category in ("permission_denied", "validation_error", "invalid_arguments",
                             "invalid_tool_arguments", "precondition_failed")
                    or (name == "todo" and category == "todo_precondition")
                    or (category in (None, "", "tool_result_error") and error.get("exception_type") in (
                        "PermissionError", "ValidationError", "ToolValidationError"))):
                return 0
        return self.record(name, succeeded=False)

    def notice(self) -> str:
        if not self.unavailable:
            return ""
        names = "、".join(sorted(self.unavailable))
        return (f"本轮暂不可用的工具：{names}。不要再调用这些工具。请以当前工具列表为准，"
                "改用可用的替代方案；无法继续时说明阻碍。")

    def record_capacity_limited(self, name: str) -> int:
        """Leave the business-failure streak unchanged for an unstarted call."""
        return self.count if name == self.tool_name else 0
