"""Memory API: stable symbols, one SQLite implementation, lazy optional services."""
from __future__ import annotations

from run.memory.rules import (
    MEMORY_SCHEMA_VERSION as MEMORY_SCHEMA_VERSION,
    TIERS as TIERS,
    TEMPORARY_TIERS as TEMPORARY_TIERS,
    MEMORY_PROFILES as MEMORY_PROFILES,
    MEMORY_DOMAINS as MEMORY_DOMAINS,
    DEFAULT_DOMAIN_RULES as DEFAULT_DOMAIN_RULES,
    MEMORY_EXTRACTION_MODES as MEMORY_EXTRACTION_MODES,
    DEFAULT_EXTRACTION_INPUT_TOKENS as DEFAULT_EXTRACTION_INPUT_TOKENS,
    DEFAULT_EXTRACTION_MAX_CANDIDATES_PER_BATCH as DEFAULT_EXTRACTION_MAX_CANDIDATES_PER_BATCH,
    MAX_EXTRACTION_CANDIDATES_PER_BATCH as MAX_EXTRACTION_CANDIDATES_PER_BATCH,
    MEMORY_OPERATION_HISTORY_LIMIT as MEMORY_OPERATION_HISTORY_LIMIT,
    FILENAME_MAX_CHARS as FILENAME_MAX_CHARS,
    MEMORY_FRAGMENT_TYPE_LIMITS as MEMORY_FRAGMENT_TYPE_LIMITS,
    DEFAULT_TIERS as DEFAULT_TIERS,
    MemoryError as MemoryError,
    MemoryConfigError as MemoryConfigError,
    MemoryIntegrityError as MemoryIntegrityError,
    TierRule as TierRule,
    MemoryLocation as MemoryLocation,
    TierPromptSelection as TierPromptSelection,
    memory_extraction_mode as memory_extraction_mode,
    memory_maintenance_mode as memory_maintenance_mode,
    memory_profile as memory_profile,
    memory_domains_for_profile as memory_domains_for_profile,
    memory_domain_rules as memory_domain_rules,
    normalize_memory_domain as normalize_memory_domain,
    memory_upgrade_threshold as memory_upgrade_threshold,
    memory_extraction_input_tokens as memory_extraction_input_tokens,
    memory_extraction_candidate_limit as memory_extraction_candidate_limit,
    tier_rules as tier_rules,
)
from run.memory.validation import (
    MemoryInputError as MemoryInputError,
    MemoryNotFound as MemoryNotFound,
    MemoryNameConflict as MemoryNameConflict,
    _normalise_text as _normalise_text,
    _key as _key,
    contains_sensitive_credential as contains_sensitive_credential,
    normalize_memory_type as normalize_memory_type,
    validate_memory_fragment_size as validate_memory_fragment_size,
    _tokens as _tokens,
    normalize_memory_filename as normalize_memory_filename,
)
from run.memory.clock import (
    BEIJING as BEIJING,
    utc_now as utc_now,
    iso as iso,
    parse_time as parse_time,
    local_day as local_day,
)
from run.memory.protection import check_anchor as _check_anchor
from run.memory.sqlite_support import _store_lock as _store_lock
from run.memory.store import MEMORY_DB_SCHEMA_VERSION as MEMORY_DB_SCHEMA_VERSION, memory_storage_status as memory_storage_status
from run.memory.fulltext import search_batch as _search_batch
from run.memory.sqlite import SqliteMemoryStore as SqliteMemoryStore


MemoryStore = SqliteMemoryStore
check_control_anchor = _check_anchor
search_fulltext_batch = _search_batch

_DOMAIN_MODULES = (
    "analysis",
    "archive",
    "candidate_work",
    "control",
    "catalog",
    "portrait",
    "evidence",
    "extraction",
    "generated_skills",
    "skill_work",
    "sources",
    "sqlite",
    "store",
    "work",
    "defrag",
    "maintenance",
    "online",
    "replacements",
)


def __getattr__(name: str):
    from importlib import import_module

    for module_name in _DOMAIN_MODULES:
        module = import_module(f"run.memory.{module_name}")
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(name)
