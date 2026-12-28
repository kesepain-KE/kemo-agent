"""Single source of truth for model-visible tool contracts.

This module is pure Python and does not import Provider, plugin implementations
or CardStore.  The registry compiles plugin manifests into these descriptors;
normalization, approval, batch admission and result mapping all read the same
metadata instead of branching on tool names or ``action`` values.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any, Mapping

CONTRACT_VERSION = "1.0"

_ANNOTATION_FIELDS = frozenset({
    "read_only",
    "destructive",
    "idempotent",
    "independent",
    "background",
    "open_world",
    "batch_coupled",
    "shell_command",
    "outbound",
    "live_thread_dependency",
    "wait_query",
    "background_submission",
    "decision_tool",
    "force_process",
})


@dataclass(frozen=True, slots=True)
class ToolAnnotations:
    """Behavior facts consumed by batch admission, dedup, timeout and approval."""

    read_only: bool = False
    destructive: bool = False
    idempotent: bool = False
    independent: bool = False
    background: bool = False
    open_world: bool = False
    batch_coupled: bool = False
    dedup_policy: str = "block"
    shell_command: bool = False
    outbound: bool = False
    live_thread_dependency: bool = False
    wait_query: bool = False
    wait_action_field: str = ""
    wait_action: str = ""
    wait_timeout_field: str = "timeout_ms"
    wait_timeout_unit: str = "ms"
    wait_default: int = 30_000
    wait_max: int = 60_000
    background_submission: bool = False
    decision_tool: bool = False
    todo_batch_family: str = ""
    time_plan_write: str = ""
    force_process: bool = False
    extra: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, raw: Any) -> "ToolAnnotations":
        if raw is None:
            return cls()
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, Mapping):
            raise ValueError("annotations 必须是对象")
        known: dict[str, Any] = {}
        extra: dict[str, Any] = {}
        for key, value in raw.items():
            if key in {
                "read_only", "destructive", "idempotent", "independent",
                "background", "open_world", "batch_coupled", "shell_command",
                "outbound", "live_thread_dependency", "wait_query",
                "background_submission", "decision_tool", "force_process",
            }:
                if not isinstance(value, bool):
                    raise ValueError(f"annotations.{key} 必须是布尔值")
                known[key] = value
            elif key in {"wait_action_field", "wait_action", "wait_timeout_field",
                         "wait_timeout_unit", "dedup_policy", "todo_batch_family",
                         "time_plan_write"}:
                if not isinstance(value, str):
                    raise ValueError(f"annotations.{key} 必须是字符串")
                known[key] = value
            elif key in {"wait_default", "wait_max"}:
                if type(value) is not int or value <= 0:
                    raise ValueError(f"annotations.{key} 必须是正整数")
                known[key] = value
            elif key == "dedup_policy":
                known[key] = value
            else:
                extra[str(key)] = value
        if "dedup_policy" in known and known["dedup_policy"] not in {"reexecute", "block"}:
            raise ValueError("annotations.dedup_policy 必须是 reexecute 或 block")
        if "wait_timeout_unit" in known and known["wait_timeout_unit"] not in {"ms", "s"}:
            raise ValueError("annotations.wait_timeout_unit 必须是 ms 或 s")
        return cls(**known, extra=extra)

    def get(self, key: str, default: Any = None) -> Any:
        if key in _ANNOTATION_FIELDS or hasattr(self, key):
            return getattr(self, key, default)
        return self.extra.get(key, default)

    def __getitem__(self, key: str) -> Any:
        if key in _ANNOTATION_FIELDS or hasattr(self, key):
            return getattr(self, key)
        return self.extra[key]

    def to_mapping(self) -> dict[str, Any]:
        result = {
            "read_only": self.read_only,
            "destructive": self.destructive,
            "idempotent": self.idempotent,
            "independent": self.independent,
            "background": self.background,
            "open_world": self.open_world,
            "batch_coupled": self.batch_coupled,
            "dedup_policy": self.dedup_policy,
        }
        for key in ("shell_command", "outbound", "live_thread_dependency", "wait_query",
                    "background_submission", "decision_tool", "force_process"):
            if getattr(self, key):
                result[key] = True
        for key in ("wait_action_field", "wait_action", "todo_batch_family", "time_plan_write"):
            value = getattr(self, key)
            if value:
                result[key] = value
        if self.wait_query:
            result.update({
                "wait_timeout_field": self.wait_timeout_field,
                "wait_timeout_unit": self.wait_timeout_unit,
                "wait_default": self.wait_default,
                "wait_max": self.wait_max,
            })
        if self.extra:
            result.update(dict(self.extra))
        return result


@dataclass(frozen=True, slots=True)
class ToolErrorInfo:
    code: str
    category: str = "tool_error"
    message: str = ""
    retryable: bool = False
    field_path: str = ""
    repair_action: str = ""
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "category": self.category,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.field_path:
            payload["field_path"] = self.field_path
        if self.repair_action:
            payload["repair_action"] = self.repair_action
        if self.details:
            payload["details"] = dict(self.details)
        return payload

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "ToolErrorInfo":
        known = {
            key: raw[key]
            for key in ("code", "category", "message", "retryable", "field_path", "repair_action")
            if key in raw and raw[key] is not None
        }
        details = {
            key: value for key, value in raw.items()
            if key not in {"code", "category", "message", "retryable", "field_path", "repair_action"}
        }
        return cls(
            code=str(known.get("code") or raw.get("exception_type") or "tool_error"),
            category=str(known.get("category") or "tool_error"),
            message=str(known.get("message") or ""),
            retryable=bool(known.get("retryable", False)),
            field_path=str(known.get("field_path") or ""),
            repair_action=str(known.get("repair_action") or ""),
            details=details,
        )


@dataclass(frozen=True, slots=True)
class ToolResult:
    ok: bool
    result: Any = None
    error: ToolErrorInfo | None = None
    artifacts: tuple[dict[str, Any], ...] = ()
    attachments: tuple[dict[str, Any], ...] = ()
    diff: Any = None
    diagnostics: tuple[dict[str, Any], ...] = ()
    execution: Mapping[str, Any] | None = None
    contract_version: str = CONTRACT_VERSION

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": bool(self.ok),
            "result": self.result,
            "contract_version": self.contract_version,
            "artifacts": [dict(item) for item in self.artifacts],
            "attachments": [dict(item) for item in self.attachments],
            "diff": self.diff,
            "diagnostics": [dict(item) for item in self.diagnostics],
            "execution": dict(self.execution) if self.execution is not None else None,
            "error": self.error.to_dict() if self.error is not None else None,
        }
        return payload

    @classmethod
    def failure(
        cls,
        code: str,
        message: str,
        *,
        category: str = "tool_error",
        retryable: bool = False,
        field_path: str = "",
        repair_action: str = "",
        details: Mapping[str, Any] | None = None,
        result: Any = None,
    ) -> "ToolResult":
        return cls(
            ok=False,
            result=result,
            error=ToolErrorInfo(
                code=code,
                category=category,
                message=message,
                retryable=retryable,
                field_path=field_path,
                repair_action=repair_action,
                details=details or {},
            ),
        )


@dataclass(frozen=True, slots=True)
class ToolDescriptor:
    name: str
    version: str
    operation: str
    title: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None
    annotations: ToolAnnotations = field(default_factory=ToolAnnotations)
    timeout_policy: str = "argument_or_default"
    result_policy: Mapping[str, Any] = field(default_factory=dict)
    error_codes: tuple[str, ...] = ()
    deprecation: Mapping[str, Any] | None = None
    tier: str = "default"
    plugin: str = ""
    permission: str = "write"
    execution_mode: str = "process"
    entrypoint: str = ""
    contract_version: str = CONTRACT_VERSION

    def to_mapping(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "operation": self.operation,
            "title": self.title,
            "description": self.description,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "annotations": self.annotations.to_mapping(),
            "timeout_policy": self.timeout_policy,
            "result_policy": dict(self.result_policy),
            "error_codes": list(self.error_codes),
            "deprecation": dict(self.deprecation) if self.deprecation else None,
            "tier": self.tier,
            "plugin": self.plugin,
            "permission": self.permission,
            "execution_mode": self.execution_mode,
            "entrypoint": self.entrypoint,
            "contract_version": self.contract_version,
        }


@dataclass(frozen=True, slots=True)
class ToolProposal:
    """Sanitized, immutable facts offered to the approval interface."""

    tool: str
    operation: str
    arguments_hash: str
    display: str
    annotations: ToolAnnotations
    permission: str = "unknown"
    target: Mapping[str, Any] = field(default_factory=dict)
    expected_writes: tuple[str, ...] = ()
    diff_summary: str = ""
    context: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def build(
        cls,
        tool: str,
        operation: str,
        arguments: Mapping[str, Any],
        *,
        display: str,
        annotations: ToolAnnotations,
        permission: str = "unknown",
        target: Mapping[str, Any] | None = None,
        expected_writes: Any = (),
        diff_summary: str = "",
        context: Mapping[str, Any] | None = None,
    ) -> "ToolProposal":
        canonical = json.dumps(
            arguments, ensure_ascii=False, sort_keys=True, default=str,
            separators=(",", ":"),
        )
        return cls(
            tool=tool,
            operation=operation,
            arguments_hash=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            display=display,
            annotations=annotations,
            permission=permission,
            target=dict(target or {}),
            expected_writes=tuple(str(item) for item in expected_writes or ()),
            diff_summary=diff_summary,
            context=dict(context or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "operation": self.operation,
            "arguments_hash": self.arguments_hash,
            "display": self.display,
            "annotations": self.annotations.to_mapping(),
            "permission": self.permission,
            "target": dict(self.target),
            "expected_writes": list(self.expected_writes),
            "diff_summary": self.diff_summary,
            "context": dict(self.context),
        }
