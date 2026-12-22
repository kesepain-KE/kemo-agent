"""kemo-agent 的配置加载。

全局默认值与一个用户的覆盖值合并。  秘密值是
在运行时从环境变量解析并且永远不会写回。"""

from __future__ import annotations

import copy
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from run.infra import record_runtime_event, natural_path_key as natural_path_key
from run.config.parsing import (
    ConfigError as ConfigError,
    dotenv_values as dotenv_values,
    load_kemo_yaml as load_kemo_yaml,
    read_json_object as read_json_object,
    read_yaml_object as read_yaml_object,
)
from run.config.merge import (
    USER_ONLY_SECTIONS as USER_ONLY_SECTIONS,
    cron_history_retention_days as cron_history_retention_days,
    token_retention_days as token_retention_days,
    cron_session_idle_close_seconds as cron_session_idle_close_seconds,
    deep_merge as deep_merge,
    memory_prompt_injection as memory_prompt_injection,
    merge_user_config as merge_user_config,
)

from provider.protocol.models import (
    normalize_kemo_reasoning_effort,
    normalize_reasoning_effort,
)


MULTIMODAL_CAPABILITIES = frozenset(
    {
        "vision",
        "image_generation",
        "image_edit",
        "audio_transcription",
        "speech_generation",
        "speech_to_speech",
        "video_understanding",
        "video_generation",
        "file_understanding",
    }
)
AGENT_MODEL_PROFILES = frozenset({"default", "cheap", "reasoning"})
SYSTEM_UPDATE_RATE_KEYS = frozenset({"sense_update_rate", "expand_update_rate"})
DEFAULT_AGENT_TIMEOUT_SECONDS = 1800
DEFAULT_COMPRESSION_TIMEOUT_SECONDS = 1800
DEFAULT_MAX_ACTIVE_CONTEXT_TOKENS = 384_000
DEFAULT_TOOL_ARGUMENT_RETRIES = 4
MAX_TOOL_ARGUMENT_RETRIES = 8
PROVIDER_API_KEY_ENVS = frozenset({
    "KEMO_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY",
})


def validate_provider_security(config: dict[str, Any]) -> None:
    """Validate Provider URLs and credential selectors without a host policy."""
    provider = config.get("provider") or {}
    if not isinstance(provider, dict):
        raise ConfigError("provider 必须是对象")
    env_name = str(provider.get("api_key_env") or "").strip()
    if env_name and env_name not in PROVIDER_API_KEY_ENVS:
        raise ConfigError(
            "provider.api_key_env 不在允许列表：" + ", ".join(sorted(PROVIDER_API_KEY_ENVS))
            + "；请将 Provider 密钥迁移到允许的环境变量并更新别名，不要复制其他服务凭据"
        )
    url = str(provider.get("base_url") or "")
    if not url:
        return
    host = ""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
        valid = (
            not any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in url)
            and "\\" not in url and parts.username is None and parts.password is None
            and bool(host) and (port is None or 1 <= port <= 65535)
            and parts.scheme in {"http", "https"}
        )
    except ValueError:
        valid = False
    if not valid:
        raise ConfigError("provider.base_url 必须是有效 HTTP 或 HTTPS 地址，不得含用户凭据")


def project_root() -> Path:
    # This module lives at ``run/config/__init__.py``.  The project root is
    # therefore two directory levels above ``run``; using ``parents[1]``
    # would incorrectly return ``run/`` and hide version/config/user data.
    return Path(__file__).resolve().parents[2]


def tool_argument_retry_limit(config: dict[str, Any]) -> int:
    tools = config.get("tools") or {}
    if not isinstance(tools, dict):
        raise ConfigError("tools 必须是对象")
    limit = tools.get("invalid_tool_arguments_retries", DEFAULT_TOOL_ARGUMENT_RETRIES)
    if type(limit) is not int or not 0 <= limit <= MAX_TOOL_ARGUMENT_RETRIES:
        raise ConfigError(f"tools.invalid_tool_arguments_retries 必须是 0 到 {MAX_TOOL_ARGUMENT_RETRIES} 的整数")
    return limit


def memory_review_times(config: dict[str, Any]) -> list[str]:
    agents = config.get("agents") or {}
    raw = agents.get("daily_memory_review_time", "02:00") if isinstance(agents, dict) else None
    times = [part.strip() for part in raw.replace("，", ",").split(",")] if isinstance(raw, str) else []
    if not times or any(not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", part) for part in times):
        raise ConfigError("agents.daily_memory_review_time 必须是逗号分隔的有效 HH:MM 时间")
    return sorted(set(times))


def validate_cardstream_settings(config: dict[str, Any]) -> None:
    import math
    interactive_decisions_enabled(config)
    task_plan_auto_accept_on_timeout(config)
    agents = config.get("agents") or {}
    if not isinstance(agents, dict):
        raise ValueError("agents 必须是对象")
    for key, default in (("token_limit", 1000000), ("output_reserve", 10000)):
        if type(agents.get(key, default)) is not int or agents.get(key, default) < 1:
            raise ValueError(f"agents.{key} 必须是正整数")
    cap = agents.get("max_active_context_tokens", DEFAULT_MAX_ACTIVE_CONTEXT_TOKENS)
    if type(cap) is not int or cap < 0:
        raise ValueError("agents.max_active_context_tokens 必须是非负整数；0 表示只按模型窗口触发")
    if "context_compression_mode" in agents:
        from run.context import compression_mode
        compression_mode(agents)
    ratio = agents.get("token_compression_ratio", .3)
    if isinstance(ratio, bool) or not isinstance(ratio, (float, int)) or not 0 < ratio < 1:
        raise ValueError("agents.token_compression_ratio 必须在 0 和 1 之间")
    timeout = agents.get("compression_timeout_seconds", DEFAULT_COMPRESSION_TIMEOUT_SECONDS)
    if isinstance(timeout, bool) or not isinstance(timeout, (float, int)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("agents.compression_timeout_seconds 必须是有限正数")
    runtime = config.get("provider_runtime") or {}
    retries = runtime.get("max_retries", 5) if isinstance(runtime, dict) else None
    if type(retries) is not int or not 0 <= retries <= 5:
        raise ValueError("provider_runtime.max_retries 必须是 0..5 的整数")


def media_asset_ttl_seconds(config: dict[str, Any]) -> int:
    section = config.get("media_assets", {})
    if not isinstance(section, dict):
        raise ConfigError("media_assets 必须是对象")
    value = section.get("ttl_seconds", 120)
    if type(value) is not int or value <= 0:
        raise ConfigError("media_assets.ttl_seconds 必须是正整数，单位为秒")
    return value


def media_local_path_roots(config: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    section = config.get("media_assets", {})
    if not isinstance(section, dict):
        raise ConfigError("media_assets 必须是对象")
    roots = section.get("local_path_roots", {})
    if not isinstance(roots, dict) or any(
        not isinstance(name, str) or not name.strip() or not isinstance(paths, list)
        or any(not isinstance(path, str) or not path.strip() for path in paths)
        for name, paths in roots.items()
    ):
        raise ConfigError("media_assets.local_path_roots 必须是用户名到本地目录列表的映射")
    return {name: tuple(path.strip() for path in paths) for name, paths in roots.items()}


def interactive_decisions_enabled(config: dict[str, Any]) -> bool:
    section = config.get("interactive_decisions", {})
    if not isinstance(section, dict) or type(section.get("enabled", False)) is not bool:
        raise ConfigError("interactive_decisions.enabled 必须是布尔值")
    return section.get("enabled", False)


def task_plan_auto_accept_on_timeout(config: dict[str, Any]) -> bool:
    section = config.get("task_plan")
    value = section.get("auto_accept_on_timeout", False) if isinstance(section, dict) else False
    if type(value) is not bool:
        raise ConfigError("task_plan.auto_accept_on_timeout 必须是布尔值")
    return value


def load_config(user: str, root: Path | None = None) -> dict[str, Any]:
    base = root or project_root()
    load_kemo_yaml(base / "kemo.yaml")
    from run.config import user_dir

    global_config = read_yaml_object(base / "config" / "global_config.yaml")
    memory_review_times(global_config)
    user_config = read_yaml_object(
        user_dir(user, base) / "user_config.yaml", allow_empty=True
    )
    merged = merge_user_config(global_config, user_config)
    # Retired options have no runtime branch. Existing user files stay intact.
    for section, keys in {
        "agents": ("context_engine", "max_rounds", "conserved_rounds", "rounds_after_compression",
                   "enable_mid_context_compression", "compression_max_attempts"),
        "history": ("schema_version", "recent_full_rounds"),
        "memory": ("recovery_max_rounds_per_scan", "extraction_batch_rounds"),
        "expand": ("realtime_injection",),
        "perception": ("realtime_injection",),
    }.items():
        if isinstance(merged.get(section), dict):
            for key in keys:
                merged[section].pop(key, None)
    merged["user"] = user
    from run.memory import memory_domain_rules, memory_maintenance_mode

    memory_domain_rules(merged)
    memory_maintenance_mode(merged)
    configured_expand_update_interval(merged)
    try:
        validate_cardstream_settings(merged)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    try:
        validate_provider_security(merged)
    except ConfigError:
        if "provider" in user_config:
            record_runtime_event(base, user, category="backend", name="provider_config_override", status="failed")
        raise
    if "provider" in user_config:
        record_runtime_event(base, user, category="backend", name="provider_config_override", status="success")
    from run.extensions import validate_multimodal_config

    validate_multimodal_config(merged)
    media_asset_ttl_seconds(merged)
    media_local_path_roots(merged)
    from run.config.web_ui import web_background, web_language

    try:
        language = web_language(merged, strict=True, allow_retired=True)
        web_background(merged, strict=True)
        if merged.get("web_ui", {}).get("language") == "ar":
            merged["web_ui"]["language"] = language
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    if (merged.get("provider") or {}).get("type") == "chat":
        from provider.chat_profiles import warn_deprecated_chat_capabilities

        warn_deprecated_chat_capabilities(merged["provider"])
    return merged


def system_update_rate(config: dict[str, Any], key: str) -> int:
    """Return a validated framework-owned module refresh rate in seconds."""

    if key not in SYSTEM_UPDATE_RATE_KEYS:
        raise ConfigError(f"未知系统模块刷新配置：{key}")
    if key == "expand_update_rate":
        return configured_expand_update_interval(config)
    task_config = config.get("task_cron_system") or {}
    if not isinstance(task_config, dict):
        return 5
    value = task_config.get(key, 5)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return 5
    return value


def configured_expand_update_interval(config: dict[str, Any]) -> int:
    """Read the canonical collector interval, accepting the old key as an alias."""
    section = config.get("cron", {})
    for key in ("task_cron_system", "expand_update"):
        if not isinstance(section, dict):
            raise ConfigError("cron.task_cron_system.expand_update.interval_seconds 必须是正整数")
        section = section.get(key, {})
    legacy = config.get("task_cron_system") or {}
    fallback = legacy.get("expand_update_rate", 30) if isinstance(legacy, dict) else 30
    if type(fallback) is not int or fallback < 1:
        fallback = 30
    value = section.get("interval_seconds", fallback) if isinstance(section, dict) else None
    if type(value) is not int or value < 1:
        raise ConfigError("cron.task_cron_system.expand_update.interval_seconds 必须是正整数")
    return value


def provider_runtime_config(config: dict[str, Any]) -> dict[str, Any]:
    validate_provider_security(config)
    provider = copy.deepcopy(config.get("provider") or {})
    provider_type = str(provider.get("type") or "").strip().lower()
    if provider_type not in {"chat", "kemo"}:
        raise ConfigError("provider.type 必须是 'chat' 或 'kemo'")

    default_env = "KEMO_API_KEY" if provider_type == "kemo" else "OPENAI_API_KEY"
    env_name = str(provider.get("api_key_env") or default_env).strip()
    api_key = str(provider.get("api_key") or "").strip()
    if not api_key and env_name:
        api_key = os.getenv(env_name, "").strip()
    if not api_key:
        raise ConfigError(f"Provider API Key 未设置；请配置环境变量 {env_name}")

    model = str(provider.get("model") or "").strip()
    model_env = "KEMO_MODEL" if provider_type == "kemo" else "OPENAI_MODEL"
    model = model or os.getenv(model_env, "").strip()
    if not model:
        raise ConfigError(f"Provider 模型未设置；请配置 provider.model 或 {model_env}")

    base_url_env = "KEMO_BASE_URL" if provider_type == "kemo" else "OPENAI_BASE_URL"
    base_url = str(provider.get("base_url") or "").strip()
    if not base_url:
        base_url = os.getenv(base_url_env, "").strip()
    base_url = base_url.rstrip("/")
    if not base_url:
        base_url = (
            "http://127.0.0.1:8741"
            if provider_type == "kemo"
            else "https://api.openai.com/v1"
        )
    validate_provider_security({**config, "provider": {**provider, "base_url": base_url}})
    # An explicit Chat URL may use /proxy/api, a complete /chat/completions
    # route or query parameters. Preserve those routes; a bare host retains
    # the established /v1 default used by Chat model discovery as well.
    if provider_type == "chat":
        parts = urlsplit(base_url)
        if not parts.path:
            base_url = urlunsplit((parts.scheme, parts.netloc, "/v1", parts.query, parts.fragment))

    provider.update(
        {
            "type": provider_type,
            "base_url": base_url,
            "api_key": api_key,
            "model": model,
            "timeout": float(provider.get("timeout", 120.0)),
            "stream": bool(provider.get("stream", True)),
            "reasoning_effort": (
                normalize_kemo_reasoning_effort(provider.get("reasoning_effort"))
                if provider_type == "kemo"
                else normalize_reasoning_effort(provider.get("reasoning_effort"))
            ),
        }
    )
    provider.pop("headers", None)
    return provider


def resolve_agent_model(
    config: dict[str, Any],
    profile: str,
    *,
    model_override: str | None = None,
) -> str:
    """Resolve an optional per-profile subagent model, falling back to main."""

    if model_override is not None and str(model_override).strip():
        return str(model_override).strip()
    normalized_profile = str(profile or "default").strip().casefold()
    if normalized_profile not in AGENT_MODEL_PROFILES:
        raise ConfigError(f"未知子代理模型档位：{normalized_profile!r}")
    profiles = config.get("agent_models") or {}
    if not isinstance(profiles, dict):
        raise ConfigError("agent_models 必须是对象")
    unknown = sorted(set(profiles) - AGENT_MODEL_PROFILES)
    if unknown:
        raise ConfigError("agent_models 包含未知项：" + ", ".join(unknown))
    selected = str(profiles.get(normalized_profile) or "").strip()
    if selected:
        return selected
    provider = config.get("provider") or {}
    if not isinstance(provider, dict):
        raise ConfigError("provider 必须是对象")
    fallback = str(provider.get("model") or "").strip()
    if not fallback:
        raise ConfigError("子代理未配置专用模型，且 provider.model 为空")
    return fallback


def resolve_capability_model(config: dict[str, Any], capability: str) -> str:
    """Resolve a dedicated multimodal model or use the configured default model."""

    name = str(capability or "").strip()
    if name not in MULTIMODAL_CAPABILITIES:
        raise ConfigError(f"未知多模态能力：{name!r}")
    models = config.get("multimodal_models") or {}
    if not isinstance(models, dict):
        raise ConfigError("multimodal_models 必须是对象")
    unknown = sorted(set(models) - MULTIMODAL_CAPABILITIES)
    if unknown:
        raise ConfigError("multimodal_models 包含未知项：" + ", ".join(unknown))
    selected = str(models.get(name) or "").strip()
    if selected:
        return selected
    provider = config.get("provider") or {}
    if not isinstance(provider, dict):
        raise ConfigError("provider 必须是对象")
    default_model = str(provider.get("model") or "").strip()
    if not default_model:
        raise ConfigError(f"{name} 未配置专用模型，且 provider.model 为空")
    return default_model


_LAZY_EXPORTS = {
    "DEFAULT_WEB_BACKGROUND": "web_ui",
    "DEFAULT_WEB_LANGUAGE": "web_ui",
    "WEB_LANGUAGES": "web_ui",
    "web_background": "web_ui",
    "web_language": "web_ui",
    "OPTIONAL_USER_FILES": "user_skeleton",
    "REQUIRED_USER_DIRS": "user_skeleton",
    "RUNTIME_GENERATED_DIRS": "user_skeleton",
    "SOUND_FILE_PREFIXES": "user_skeleton",
    "TEMPLATE_BACKGROUND_FILE": "user_skeleton",
    "TEMPLATE_ONLY_EMPTY_DIRS": "user_skeleton",
    "_contains_reparse_point": "user_skeleton",
    "ensure_user_skeleton": "user_skeleton",
    "inspect_user_skeleton": "user_skeleton",
    "MainAgentSourcePolicy": "source_policy",
    "NameFilter": "source_policy",
    "PLUGIN_PERMISSIONS": "source_policy",
    "UserDataError": "users",
    "ensure_user": "users",
    "list_users": "users",
    "user_dir": "users",
    "user_template_dir": "users",
    "validate_user_name": "users",
    "write_json_if_empty": "users",
    "IGNORED_RUNTIME_DIRECTORY_NAMES": "prompt_source_helpers",
    "PerceptionError": "prompt_source_helpers",
    "PromptRegistrationError": "prompt_source_helpers",
    "PromptSourceError": "prompt_source_helpers",
    "SkillDescriptor": "prompt_source_helpers",
    "iter_files": "prompt_source_helpers",
    "parse_skill_descriptor": "prompt_source_helpers",
    "read_optional_text": "prompt_source_helpers",
    "read_required_text": "prompt_source_helpers",
    "relative_path": "prompt_source_helpers",
    "truncate_chars": "prompt_source_helpers",
    "PromptSourceRegistry": "prompt_sources",
    "load_prompt_source_registry": "prompt_sources",
    "read_dynamic_tail": "prompt_sources",
    "MarkdownFence": "markdown",
    "MarkdownHeading": "markdown",
    "MarkdownStructure": "markdown",
    "scan_markdown_structure": "markdown",
    "DEFAULT_CHAR_LIMITS": "prompt",
    "DEFAULT_IMPORTANT_MEMORY_MAX_CHARS": "prompt",
    "DEFAULT_TEMPORARY_MEMORY_LIMITS": "prompt",
    "INJECTION_MODE": "prompt",
    "PROMPT_SECTION_ORDER": "prompt",
    "PromptBundle": "prompt",
    "PromptConfigError": "prompt",
    "PromptSection": "prompt",
    "PromptSettings": "prompt",
    "build_prompt_bundle": "prompt",
    "build_system_prompt": "prompt",
    "parse_prompt_settings": "prompt",
    "refresh_memory_prompt_bundle": "prompt",
}


def __getattr__(name: str) -> Any:
    from importlib import import_module

    module = _LAZY_EXPORTS.get(name)
    if module is None:
        raise AttributeError(name)
    return getattr(import_module(f"run.config.{module}"), name)
