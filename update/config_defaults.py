"""Default configuration merge and version-specific default migration."""

from __future__ import annotations

import copy

from ._utils import UpdateError, compare_versions


def merge_remote_defaults(source: object, target: object) -> object:
    """Add remote defaults recursively while preserving every local value."""

    if not isinstance(source, dict) or not isinstance(target, dict):
        return copy.deepcopy(target)
    merged = copy.deepcopy(source)
    for key, value in target.items():
        if key in merged:
            merged[key] = merge_remote_defaults(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def migrate_global_config_defaults(
    merged: dict,
    *,
    source_json: dict,
    target_json: dict,
    source_version: str,
    target_version: str,
) -> dict:
    """Migrate exact legacy defaults without replacing operator customizations."""

    if not source_version or not target_version:
        return merged
    try:
        is_legacy_upgrade = (
            compare_versions(target_version, "1.3.1") <= 0
            and compare_versions(source_version, "1.3.2") >= 0
        )
    except UpdateError:
        return merged
    if not is_legacy_upgrade:
        return merged
    source_cron = source_json.get("cron")
    target_cron = target_json.get("cron")
    merged_cron = merged.get("cron")
    if (
        isinstance(source_cron, dict)
        and isinstance(target_cron, dict)
        and isinstance(merged_cron, dict)
        and source_cron.get("session_idle_close_seconds") == 5400
        and target_cron.get("session_idle_close_seconds") == 86400
    ):
        merged_cron["session_idle_close_seconds"] = 5400
    return merged
