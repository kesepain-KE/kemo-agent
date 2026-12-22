"""Global defaults and user-owned overrides, independent of file I/O."""
from __future__ import annotations

import copy
from typing import Any, Literal

from run.config.parsing import ConfigError


USER_ONLY_SECTIONS = frozenset(
    {
        "provider",
        "agent_models",
        "multimodal_models",
        "multimodal_routing",
        "knowledge",
        "skills",
        "expand",
        "perception",
        "plugins",
        "web_ui",
        "interactive_decisions",
    }
)


def cron_history_retention_days(config: dict[str, Any]) -> int:
    """Global-only cleanup policy. Invalid values fail closed, never delete data."""
    cron = config.get("cron", {})
    if not isinstance(cron, dict):
        raise ConfigError("cron 必须是对象")
    value = cron.get("history_retention_days", 7)
    if type(value) is not int or not 0 <= value <= 3650:
        raise ConfigError("cron.history_retention_days 必须是 0 到 3650 的整数；0 表示永久保留")
    return value


def token_retention_days(config: dict[str, Any]) -> int:
    """Account-wide numeric log only. Never infer expiry from ordinary log retention."""
    cron = config.get("cron", {})
    if not isinstance(cron, dict):
        raise ConfigError("cron 必须是对象")
    days = cron.get("token_retention_days", 0)
    if type(days) is not int or not 0 <= days <= 3650:
        raise ConfigError("cron.token_retention_days 必须是 0 到 3650 的整数；0 表示永久保留")
    return days


def cron_session_idle_close_seconds(config: dict[str, Any]) -> int:
    """Global-only idle-session fallback threshold."""
    cron = config.get("cron", {})
    if not isinstance(cron, dict):
        raise ConfigError("cron 必须是对象")
    value = cron.get("session_idle_close_seconds", 90 * 60)
    if type(value) is not int or value < 3600:
        raise ConfigError("cron.session_idle_close_seconds 必须是至少 3600 秒的整数")
    return value


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def memory_prompt_injection(
    config: dict[str, Any], *, kind: Literal["tiered", "important"] | None = None,
) -> bool:
    memory = config.get("memory") or {}
    if not isinstance(memory, dict):
        raise ConfigError("memory 必须是对象")
    field = "prompt_injection" if kind is None else f"{kind}_prompt_injection"
    value = memory.get(field, True)
    if not isinstance(value, bool):
        raise ConfigError(f"memory.{field} 必须是布尔值")
    return value if kind is None else memory_prompt_injection(config) and value


def merge_user_config(
    global_config: dict[str, Any], user_config: dict[str, Any]
) -> dict[str, Any]:
    """Merge framework defaults with one user's private runtime choices.

    Provider routing and main-agent source selection are user-owned.  Keeping
    those sections out of the global merge prevents a stale global file from
    silently becoming a credential/model or data-scope fallback.
    """

    global_defaults = {
        key: value
        for key, value in global_config.items()
        if key not in USER_ONLY_SECTIONS
    }
    if isinstance(plan_defaults := global_defaults.get("task_plan"), dict):
        global_defaults["task_plan"] = {key: value for key, value in plan_defaults.items()
                                        if key != "auto_accept_on_timeout"}
    user_media = user_config.get("media_assets")
    if isinstance(user_media, dict) and "local_path_roots" in user_media:
        raise ConfigError("media_assets.local_path_roots 仅支持全局配置")
    merged = deep_merge(global_defaults, user_config)
    # Retired host policies do not affect user-owned Provider routes.
    merged.pop("provider_security", None)
    memory = merged.get("memory")
    if memory is None:
        memory = merged["memory"] = {}
    if not isinstance(memory, dict):
        raise ConfigError("memory 必须是对象")
    memory["prompt_injection"] = memory_prompt_injection(global_config)
    sources = (user_config.get("memory") or {}).get("portrait_sources", ["seven_days", "one_month", "half_year"])
    if not isinstance(sources, list) or any(t not in ("seven_days","one_month","half_year","permanent") for t in sources):
        raise ConfigError("memory.portrait_sources 必须是有效档位数组")
    memory["portrait_sources"] = list(dict.fromkeys(sources))
    # Category switches belong to the user; global copies never become defaults.
    for kind in ("tiered", "important"):
        field = f"{kind}_prompt_injection"
        memory[field] = (user_config.get("memory") or {}).get(field, True)
        memory_prompt_injection(merged, kind=kind)
    retention_days = cron_history_retention_days(global_config)
    usage_days = token_retention_days(global_config)
    idle_close_seconds = cron_session_idle_close_seconds(global_config)
    if isinstance(merged.get("cron", {}), dict):
        merged.setdefault("cron", {})["history_retention_days"] = retention_days
        merged["cron"]["token_retention_days"] = usage_days
        merged.setdefault("cron", {})["session_idle_close_seconds"] = idle_close_seconds
    for section in USER_ONLY_SECTIONS:
        if section in user_config:
            merged[section] = copy.deepcopy(user_config[section])
        else:
            merged.pop(section, None)
    return merged
