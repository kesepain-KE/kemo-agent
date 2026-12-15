"""Tiered user-memory API backed by a per-user SQLite database."""

from __future__ import annotations

import re
import threading
import unicodedata
import warnings
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from run.memory.sqlite import SqliteMemoryStore
from run.memory.store import MEMORY_DB_SCHEMA_VERSION, memory_storage_status as memory_storage_status
from run.memory.fulltext import search_batch as search_fulltext_batch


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
DEFAULT_EXTRACTION_MAX_CANDIDATES_PER_BATCH = 30
MAX_EXTRACTION_CANDIDATES_PER_BATCH = 40
MEMORY_OPERATION_HISTORY_LIMIT = 512
FILENAME_MAX_CHARS = 100
MEMORY_FRAGMENT_TYPE_LIMITS = {"A": 2000, "B": 300}
DEFAULT_TIERS = {
    "seven_days": {"days": 7, "upgrade_threshold": 3, "next": "one_month"},
    "one_month": {"days": 30, "upgrade_threshold": 10, "next": "half_year"},
    "half_year": {"days": 180, "upgrade_threshold": 60, "next": None},
}
_WORD_RE = re.compile(r"[A-Za-z0-9_\-]+|[\u4e00-\u9fff]")
_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\r\n]')
_SECRET_RE = re.compile(
    r"(?i)(?:api[_ -]?key|token|password|passwd|secret|cookie|private[_ -]?key|验证码|密码|密钥|令牌)"
    r"""["'”’]?\s*(?::|=|：|是|为|is)\s*[^\s,;，；]{4,}|\bsk-[A-Za-z0-9_-]{8,}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----"""
)
_WINDOWS_RESERVED = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{index}" for index in range(1, 10)),
    *(f"lpt{index}" for index in range(1, 10)),
}
_STORE_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_STORE_LOCKS_GUARD = threading.Lock()
BEIJING = ZoneInfo("Asia/Shanghai")


def _store_lock(root: Path, user: str) -> threading.RLock:
    key = (str(root.resolve()).casefold(), user)
    with _STORE_LOCKS_GUARD:
        return _STORE_LOCKS.setdefault(key, threading.RLock())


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


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def local_day(value: datetime | None = None) -> str:
    return (value or utc_now()).astimezone(BEIJING).date().isoformat()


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
    if domain == "state":
        return None
    if domain in rules:
        return rules[domain]["upgrade_threshold"]
    # Legacy fact rules treat a null threshold as zero; keep that behavior.
    return int(tier_rules(config)[tier].upgrade_threshold or 0)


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


def _normalise_text(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip()


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", _normalise_text(value).casefold())


def contains_sensitive_credential(text: str) -> bool:
    return bool(_SECRET_RE.search(text))


def normalize_memory_type(value: Any) -> str | None:
    """Normalize the promotion-only A/B granularity classification."""

    if value is None or not str(value).strip():
        return None
    normalized = unicodedata.normalize("NFKC", str(value)).strip().upper()
    aliases = {
        "A": "A",
        "A类": "A",
        "PROFILE": "A",
        "B": "B",
        "B类": "B",
        "FACT": "B",
    }
    memory_type = aliases.get(normalized)
    if memory_type is None:
        raise MemoryError("memory_type 只允许 A 或 B")
    return memory_type


def validate_memory_fragment_size(
    content: Any,
    memory_type: Any = None,
    *,
    operation: str = "记忆晋升",
    require_explicit_type: bool = False,
) -> tuple[str, str | None]:
    """Fail closed when a promotion would preserve an oversized fragment.

    B-class facts have a 300-character hard ceiling (200 is the normal target),
    while A-class profile clusters have a 2000-character emergency ceiling.
    Content over the B ceiling must explicitly declare itself as A so a missing
    model classification cannot silently turn a large fact into a profile blob.
    """

    normalized_content = _normalise_text(content)
    if not normalized_content:
        raise MemoryError(f"{operation}内容不能为空")
    normalized_type = normalize_memory_type(memory_type)
    if normalized_type is None:
        if (
            require_explicit_type
            and len(normalized_content) > MEMORY_FRAGMENT_TYPE_LIMITS["B"]
        ):
            raise MemoryError(
                f"{operation}内容超过 {MEMORY_FRAGMENT_TYPE_LIMITS['B']} 字，"
                "必须声明 memory_type=A 或先拆分"
            )
        if len(normalized_content) > MEMORY_FRAGMENT_TYPE_LIMITS["A"]:
            raise MemoryError(
                f"{operation}内容超过 {MEMORY_FRAGMENT_TYPE_LIMITS['A']} 字，必须先拆分"
            )
        return normalized_content, None
    limit = MEMORY_FRAGMENT_TYPE_LIMITS[normalized_type]
    if len(normalized_content) > limit:
        raise MemoryError(
            f"{operation}的 {normalized_type} 类内容超过 {limit} 字，必须先拆分"
        )
    return normalized_content, normalized_type


def _tokens(text: str) -> set[str]:
    normal = unicodedata.normalize("NFKC", text).casefold()
    words = _WORD_RE.findall(normal)
    result = set(words)
    chinese = "".join(
        item for item in words if len(item) == 1 and "\u4e00" <= item <= "\u9fff"
    )
    result.update(
        chinese[index : index + 2] for index in range(max(0, len(chinese) - 1))
    )
    return {item for item in result if item}


def normalize_memory_filename(value: Any) -> str:
    title = unicodedata.normalize("NFKC", str(value or "")).strip()
    if title.casefold().endswith(".md"):
        title = title[:-3]
    title = _INVALID_FILENAME_RE.sub("", title)
    title = " ".join(title.split()).strip(" .")[:FILENAME_MAX_CHARS].strip(" .")
    if not title:
        raise MemoryError("记忆文件名不能为空")
    if title.casefold() in _WINDOWS_RESERVED:
        title = f"_{title}"[:FILENAME_MAX_CHARS]
    return f"{title}.md"


MemoryStore = SqliteMemoryStore

_DOMAIN_MODULES = (
    "analysis",
    "archive",
    "candidate_work",
    "evidence",
    "extraction",
    "generated_skills",
    "skill_work",
    "sources",
    "sqlite",
    "store",
    "work",
    "defrag",
    "replacements",
)


def __getattr__(name: str):
    from importlib import import_module

    for module_name in _DOMAIN_MODULES:
        module = import_module(f"run.memory.{module_name}")
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(name)
