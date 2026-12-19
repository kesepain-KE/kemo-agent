"""Memory domain contracts, tier policies and configuration defaults."""
from __future__ import annotations

import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from run.memory.store import MEMORY_DB_SCHEMA_VERSION

MEMORY_SCHEMA_VERSION = MEMORY_DB_SCHEMA_VERSION
TIERS = ("seven_days", "one_month", "half_year", "permanent")
TEMPORARY_TIERS = TIERS[:-1]
MEMORY_PROFILES = frozenset({"work", "companion"})
MEMORY_DOMAINS = ("fact", "relation", "state")
DEFAULT_DOMAIN_RULES = {
    "relation": {"upgrade_threshold": 1},
    "state": {"upgrade_threshold": None, "refresh_expiry_on_update": True},
}
MEMORY_EXTRACTION_MODES = frozenset(
    {"disabled", "compression_only", "background"}
)
DEFAULT_EXTRACTION_INPUT_TOKENS = 12000
DEFAULT_EXTRACTION_MAX_CANDIDATES_PER_BATCH = 60
MAX_EXTRACTION_CANDIDATES_PER_BATCH = 80
MEMORY_OPERATION_HISTORY_LIMIT = 512
FILENAME_MAX_CHARS = 100
# A/B 只区分写作粒度，统一按 3200 字目标、4000 码点硬限。
MEMORY_FRAGMENT_TYPE_LIMITS = {"A": 4000, "B": 4000}
DEFAULT_TIERS = {
    "seven_days": {"days": 7, "upgrade_threshold": 3, "next": "one_month"},
    "one_month": {"days": 30, "upgrade_threshold": 10, "next": "half_year"},
    "half_year": {"days": 180, "upgrade_threshold": 60, "next": None},
}


class MemoryError(RuntimeError):
    pass


class MemoryConfigError(MemoryError):
    pass


class MemoryIntegrityError(MemoryError):
    def __init__(self, issue: str, message: str) -> None:
        super().__init__(message)
        self.issue = issue


@dataclass(frozen=True, slots=True)
class TierRule:
    name: str
    days: int | None
    upgrade_threshold: int | None
    next: str | None


@dataclass(frozen=True, slots=True)
class MemoryLocation:
    """Database identity for callers that promote a fragment."""

    tier: str
    filename: str


@dataclass(frozen=True, slots=True)
class TierPromptSelection:
    tier: str
    items: tuple[dict[str, Any], ...]
    text: str
    selected_ids: tuple[str, ...]
    original_chars: int
    injected_chars: int
    original_items: int
    injected_items: int
    truncated: bool
    source_files: tuple[Path, ...]
    integrity_warnings: tuple[str, ...] = ()


def memory_maintenance_mode(config: dict[str, Any]) -> str:
    value = (config.get("memory") or {}).get("fragment_maintenance", "auto")
    if value not in ("preview", "exact", "auto"):
        raise MemoryConfigError("memory.fragment_maintenance 只允许 preview、exact 或 auto")
    return value


def memory_extraction_mode(config: dict[str, Any]) -> str:
    raw_memory = config.get("memory") or {}
    if not isinstance(raw_memory, dict):
        raise MemoryConfigError("memory 必须是对象")
    raw_mode = raw_memory.get("extraction_mode")
    if raw_mode is None:
        if raw_memory.get("auto_extract_on_commit") is not True:
            return "compression_only"
        raw_mode = "on_commit"
    mode = str(raw_mode).strip().casefold()
    if mode == "on_commit":
        warnings.warn("on_commit 已废弃，按 background 处理；请改用 memory.extraction_mode", FutureWarning, stacklevel=2)
        return "background"
    if mode not in MEMORY_EXTRACTION_MODES:
        allowed = ", ".join(sorted(MEMORY_EXTRACTION_MODES))
        raise MemoryConfigError(f"memory.extraction_mode 只允许 {allowed}")
    return mode


def memory_profile(config: dict[str, Any]) -> str:
    raw = config.get("memory", {})
    if not isinstance(raw, dict):
        raise MemoryConfigError("memory 必须是对象")
    value = raw.get("profile", "companion")
    if not isinstance(value, str) or value not in MEMORY_PROFILES:
        raise MemoryConfigError("memory.profile 只允许 work 或 companion")
    return value


def memory_domains_for_profile(config: dict[str, Any]) -> tuple[str, ...]:
    return MEMORY_DOMAINS if memory_profile(config) == "companion" else ("fact",)


def memory_domain_rules(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    profile = memory_profile(config)
    raw = config.get("memory", {}).get("domain_rules", {})
    if not isinstance(raw, dict) or set(raw) - set(DEFAULT_DOMAIN_RULES):
        raise MemoryConfigError("memory.domain_rules 只允许 relation 或 state 对象")
    rules = {name: dict(values) for name, values in DEFAULT_DOMAIN_RULES.items()}
    for name, values in raw.items():
        if not isinstance(values, dict) or set(values) - set(rules[name]):
            raise MemoryConfigError(f"memory.domain_rules.{name} 包含未知配置项")
        rules[name].update(values)
    for name, values in rules.items():
        threshold = values["upgrade_threshold"]
        if threshold is not None and (type(threshold) is not int or threshold < 0):
            raise MemoryConfigError(
                f"memory.domain_rules.{name}.upgrade_threshold 必须是非负整数或 null"
            )
    if rules["state"]["upgrade_threshold"] is not None:
        warnings.warn("状态记忆不晋升，已忽略 state.upgrade_threshold", FutureWarning, stacklevel=2)
        rules["state"]["upgrade_threshold"] = None
    if type(rules["state"]["refresh_expiry_on_update"]) is not bool:
        raise MemoryConfigError("memory.domain_rules.state.refresh_expiry_on_update 必须是 bool")
    return rules if profile == "companion" else {}


def normalize_memory_domain(value: Any) -> str:
    if value is None or value == "":
        return "fact"
    if not isinstance(value, str) or value not in MEMORY_DOMAINS:
        raise MemoryError("memory_domain 只允许 fact、relation 或 state")
    return value


def memory_upgrade_threshold(
    config: dict[str, Any], tier: str, domain: str,
) -> int | None:
    domain = normalize_memory_domain(domain)
    rules = memory_domain_rules(config)
    if domain == "state" or (domain == "relation" and (tier == "half_year" or domain not in rules)):
        return None
    if domain in rules:
        return rules[domain]["upgrade_threshold"]
    return tier_rules(config)[tier].upgrade_threshold or None


def memory_extraction_input_tokens(config: dict[str, Any]) -> int:
    raw_memory = config.get("memory") or {}
    if not isinstance(raw_memory, dict):
        raise MemoryConfigError("memory 必须是对象")
    raw_value = raw_memory.get(
        "extraction_input_tokens", DEFAULT_EXTRACTION_INPUT_TOKENS
    )
    if type(raw_value) is not int or not 512 <= raw_value <= 64000:
        raise MemoryConfigError("memory.extraction_input_tokens 必须是 512..64000 的整数")
    return raw_value


def memory_extraction_candidate_limit(
    config: dict[str, Any],
    round_count: int,
) -> int:
    # Candidate capacity follows the number of independent durable facts, not
    # the number of conversation rounds in the extraction batch.  Keep the
    # parameter for the public helper contract, but do not silently discard
    # the third and later facts from a single information-dense user turn.
    del round_count
    raw_memory = config.get("memory") or {}
    if not isinstance(raw_memory, dict):
        raise MemoryConfigError("memory 必须是对象")
    raw_value = raw_memory.get(
        "extraction_max_candidates_per_batch",
        DEFAULT_EXTRACTION_MAX_CANDIDATES_PER_BATCH,
    )
    if isinstance(raw_value, bool):
        raise MemoryConfigError(
            "memory.extraction_max_candidates_per_batch 必须是正整数"
        )
    try:
        configured = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise MemoryConfigError(
            "memory.extraction_max_candidates_per_batch 必须是正整数"
        ) from exc
    if configured < 1:
        raise MemoryConfigError(
            "memory.extraction_max_candidates_per_batch 必须是正整数"
        )
    return min(configured, MAX_EXTRACTION_CANDIDATES_PER_BATCH)


def tier_rules(config: dict[str, Any]) -> dict[str, TierRule]:
    raw = (config.get("memory") or {}).get("tiers", DEFAULT_TIERS)
    if not isinstance(raw, dict):
        raise MemoryConfigError("memory.tiers 必须是对象")
    unknown = sorted(set(raw) - set(TEMPORARY_TIERS))
    if unknown:
        raise MemoryConfigError(
            "memory.tiers 只声明临时层，包含未知项：" + ", ".join(unknown)
        )
    rules: dict[str, TierRule] = {}
    for name in TEMPORARY_TIERS:
        item = raw.get(name)
        if not isinstance(item, dict):
            raise MemoryConfigError(f"memory.tiers.{name} 未配置")
        days = item.get("days")
        threshold = item.get("upgrade_threshold")
        next_name = item.get("next")
        if days is not None and (
            not isinstance(days, int) or isinstance(days, bool) or days <= 0
        ):
            raise MemoryConfigError(f"memory.tiers.{name}.days 必须是正整数或 null")
        if threshold is not None and (
            not isinstance(threshold, int)
            or isinstance(threshold, bool)
            or threshold < 0
        ):
            raise MemoryConfigError(
                f"memory.tiers.{name}.upgrade_threshold 必须是非负整数或 null"
            )
        if next_name is not None and next_name not in TEMPORARY_TIERS:
            raise MemoryConfigError(f"memory.tiers.{name}.next 无效")
        effective_next = (
            "permanent" if name == "half_year" and next_name is None else next_name
        )
        rules[name] = TierRule(name, days, threshold, effective_next)
    rules["permanent"] = TierRule("permanent", None, None, None)
    if [rules[name].next for name in TEMPORARY_TIERS] != [
        "one_month",
        "half_year",
        "permanent",
    ]:
        raise MemoryConfigError(
            "记忆档位升级路径必须是 seven_days→one_month→half_year→permanent"
        )
    return rules
