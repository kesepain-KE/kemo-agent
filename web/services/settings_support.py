"""Pure configuration/version helpers shared by the settings service.

The service mixin owns request validation and persistence; this module owns
side-effect-free redaction/merge helpers and the remote version probe.
"""

from __future__ import annotations

import json
import math
import socket
from typing import Any
import urllib.error
import urllib.request

from web.constants import _REDACTED, _SENSITIVE_CONFIG_KEYS
from web.errors import InvalidRequestError


class _VersionCheckFailure(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _fetch_remote_version_manifest(url: str, timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "kemo-agent-web-version-check"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise _VersionCheckFailure(
                "remote_manifest_missing",
                "云端 version.json 不存在，请检查发布分支是否完整。",
            ) from exc
        raise _VersionCheckFailure(
            "remote_http_error",
            f"GitHub 返回 HTTP {exc.code}，请稍后重新检查。",
        ) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise _VersionCheckFailure(
            "remote_timeout",
            "连接 GitHub 超时，请检查服务器网络后重试。",
        ) from exc
    except urllib.error.URLError as exc:
        raise _VersionCheckFailure(
            "remote_unreachable",
            "无法连接 GitHub，请检查服务器网络或代理设置。",
        ) from exc
    except (OSError, UnicodeError) as exc:
        raise _VersionCheckFailure(
            "remote_unreachable",
            "读取云端版本信息失败，请检查服务器网络后重试。",
        ) from exc
    except json.JSONDecodeError as exc:
        raise _VersionCheckFailure(
            "invalid_remote_manifest",
            "云端 version.json 格式错误，暂时无法比较版本。",
        ) from exc
    if not isinstance(payload, dict):
        raise _VersionCheckFailure(
            "invalid_remote_manifest",
            "云端 version.json 不是有效对象，暂时无法比较版本。",
        )
    return payload


def _positive_float_or_default(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) and parsed > 0 else default


def _contains_redacted_placeholder(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_contains_redacted_placeholder(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_redacted_placeholder(item) for item in value)
    return value == _REDACTED


# Null is a runtime value for these memory rules, rather than a request to
# delete the key and inherit its default.
_NULLABLE_MEMORY_FIELDS = {
    *(f"memory.tiers.{tier}.{field}" for tier in ("seven_days", "one_month", "half_year")
      for field in ("days", "upgrade_threshold", "next")),
    "memory.domain_rules.relation.upgrade_threshold",
}


def _merge_patch(
    target: dict[str, Any], changes: dict[str, Any], *, prefix: str = "",
) -> dict[str, Any]:
    result = dict(target)
    for key, value in changes.items():
        if not isinstance(key, str) or not key:
            raise InvalidRequestError("配置字段名必须是非空字符串")
        dotted = f"{prefix}.{key}" if prefix else key
        if value is None and dotted not in _NULLABLE_MEMORY_FIELDS:
            result.pop(key, None)
        elif isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge_patch(result[key], value, prefix=dotted)
        else:
            # Assign plain values as-is so nested nulls still reach the section
            # validators instead of being normalised into empty objects.
            result[key] = value
    return result


def _is_sensitive_key(key: str) -> bool:
    lowered = key.casefold()
    return lowered in _SENSITIVE_CONFIG_KEYS or lowered.endswith("_secret")


USER_MEMORY_FIELDS = (
    "tiered_prompt_injection", "temporary_prompt_injection", "permanent_prompt_injection",
    "important_prompt_injection", "portrait_sources",
)
USER_MEMORY_PATHS = tuple(f"memory.{name}" for name in USER_MEMORY_FIELDS)


def config_has_path(value: dict[str, Any], dotted: str) -> bool:
    current: Any = value
    for part in dotted.split("."):
        if not isinstance(current, dict) or part not in current:
            return False
        current = current[part]
    return True


def config_source(dotted: str, user_config: dict[str, Any], global_config: dict[str, Any]) -> str:
    from run.config import USER_ONLY_SECTIONS

    global_only = {"cron.history_retention_days", "cron.token_retention_days", "memory.prompt_injection"}
    split = {"memory.temporary_prompt_injection", "memory.permanent_prompt_injection"}
    if dotted not in global_only and config_has_path(user_config, dotted):
        return "user"
    if dotted in split and config_has_path(user_config, "memory.tiered_prompt_injection"):
        return "user"
    if dotted in USER_MEMORY_PATHS or dotted.split(".", 1)[0] in USER_ONLY_SECTIONS:
        return "default"
    return "global" if config_has_path(global_config, dotted) else "default"


def _redact_config(value: Any, path: tuple[str, ...] = ()) -> tuple[Any, list[str]]:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        redacted: list[str] = []
        for key, item in value.items():
            rendered = str(key)
            current = (*path, rendered)
            if _is_sensitive_key(rendered):
                result[rendered] = _REDACTED
                redacted.append(".".join(current))
                continue
            clean, nested = _redact_config(item, current)
            result[rendered] = clean
            redacted.extend(nested)
        return result, redacted
    if isinstance(value, list):
        list_result = []
        redacted = []
        for index, item in enumerate(value):
            clean, nested = _redact_config(item, (*path, str(index)))
            list_result.append(clean)
            redacted.extend(nested)
        return list_result, redacted
    return value, []




def validate_settings_patch(config: dict[str, Any], changes: dict[str, Any], *, global_scope: bool = False) -> None:
    """Validate editable configuration at the HTTP write boundary."""
    from run.config import memory_review_times, validate_provider_security
    from run.memory import (
        memory_domain_rules, memory_extraction_candidate_limit,
        memory_extraction_input_tokens, memory_extraction_mode, memory_maintenance_mode, tier_rules,
    )

    if global_scope:
        if {"web_ui", "interactive_decisions"}.intersection(changes):
            raise ValueError("web_ui 和 interactive_decisions 仅支持用户配置")
        if isinstance(plan := changes.get("task_plan"), dict) and "auto_accept_on_timeout" in plan:
            raise ValueError("task_plan.auto_accept_on_timeout 仅支持用户配置")

    boolean_fields = {
        "tools.enabled", "task_plan.auto_retry_on_fix", "task_plan.auto_accept_on_timeout", "cron.enabled",
        "memory.history_read_enabled", "runtime_host.enable_background_scheduler", "web.sensitive_input_check",
        "memory.domain_rules.state.refresh_expiry_on_update",
    }
    # Bounds match the runtime consumers. Fractional seconds are accepted only
    # where the consumer uses a floating point duration.
    number_fields = {
        "memory.important_memory_output_max_chars": (1, 24000, True),
        "agents.important_memory_review_hours": (1 / 60, None, False),
        "agent_runtime.default_timeout": (1, None, True),
        "agent_runtime.timeout_survival_seconds": (0, None, False),
        "agent_runtime.completion_drain_timeout_seconds": (0.01, None, False),
        "history_summary.poll_interval": (0.01, None, False),
        "history_summary.max_jobs_per_cycle": (1, None, True),
        "history_summary.max_attempts": (1, None, True),
        "cron.log_retention_days": (0, None, True),
        "cron.token_retention_days": (0, 3650, True),
        "task_cron_system.sense_update_rate": (1, None, True),
        "task_cron_system.module_update_timeout": (1, None, True),
        "task_cron_system.runtime_checkpoint_seconds": (0.01, None, False),
        "task_cron_system.success_log_flush_seconds": (0.01, None, False),
        "message.max_workers": (1, None, True),
    }

    def check(patch: dict[str, Any], prefix: str = "") -> None:
        for key, value in patch.items():
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                check(value, path)
            if path in boolean_fields and type(value) is not bool:
                raise ValueError(f"{path} 必须是布尔值")
            if path == "web.sensitive_input_check" and not global_scope:
                raise ValueError(f"{path} 仅支持全局配置")
            if path in number_fields and value is not None:
                minimum, maximum, integer = number_fields[path]
                if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or (integer and type(value) is not int)
                    or value < minimum or (maximum is not None and value > maximum)):
                    raise ValueError(f"{path} 必须是大于等于 {minimum:g} 的有限{'整数' if integer else '数值'}")
            if path == "agents.daily_memory_review_time":
                if not global_scope:
                    raise ValueError(f"{path} 仅支持全局配置")
                memory_review_times({"agents": {key: value}})
            if path == "history_summary.retry_delays_seconds" and value is not None:
                if not isinstance(value, list) or not value or any(type(item) is not int or item < 1 for item in value):
                    raise ValueError(f"{path} 必须是非空正整数数组")
            if path == "plugins.permissions" and value is not None:
                if not isinstance(value, list) or any(not isinstance(item, str) or item not in {"read", "write", "delete", "external"} for item in value):
                    raise ValueError(f"{path} 只允许 read、write、delete、external 数组")

    check(changes)
    agent_changes = changes.get("agents")
    if (isinstance(agent_changes, dict) and agent_changes.get("context_compression_mode") == "soft_limit"
            and (config.get("agents") or {}).get("max_active_context_tokens") == 0):
        raise ValueError("手动软上限必须大于 0")
    if "memory" in changes:
        memory = changes["memory"]
        if isinstance(memory, dict):
            if str(memory.get("extraction_mode")).strip().casefold() == "on_commit" or "auto_extract_on_commit" in memory:
                raise ValueError("on_commit 已废弃，请使用 background")
            rules = memory.get("domain_rules")
            state = rules.get("state") if isinstance(rules, dict) else None
            if isinstance(state, dict) and "upgrade_threshold" in state:
                raise ValueError("状态记忆不晋升，不能设置晋升阈值")
        memory_maintenance_mode(config)
        memory_domain_rules(config)
        memory_extraction_mode(config)
        memory_extraction_input_tokens(config)
        memory_extraction_candidate_limit(config, 1)
        tier_rules(config)
    if "provider" in changes:
        validate_provider_security(config)


def validate_settings_document(config: dict[str, Any]) -> None:
    """Validate one merged document with the rules the runtime itself applies."""
    from provider.retry import RetryManager
    from run.config import (
        media_asset_ttl_seconds, media_local_path_roots, memory_prompt_injection,
        parse_prompt_settings, tool_argument_retry_limit, validate_cardstream_settings,
    )

    validate_cardstream_settings(config)
    media_asset_ttl_seconds(config)
    media_local_path_roots(config)
    for kind in ("tiered", "important"):
        memory_prompt_injection(config, kind=kind)
    parse_prompt_settings(config)
    tool_argument_retry_limit(config)
    RetryManager(max_retries=(config.get("provider_runtime") or {}).get("max_retries", 3))
