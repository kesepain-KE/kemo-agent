"""Preview the global YAML without writing it or revealing its values."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ._utils import UpdateError, _is_sensitive_key, read_yaml, redact_text
from .config_defaults import merge_remote_defaults, migrate_global_config_defaults
from .file_plan import file_digest, regular_path


GLOBAL_CONFIG = "config/global_config.yaml"
POLICIES = {"add-missing": "增量保留", "preserve": "完全保留", "replace": "全量替换"}


@dataclass(frozen=True)
class ConfigPlan:
    policy: str
    before: str | None
    source_hash: str
    content: bytes | None = field(repr=False)
    changes: tuple[tuple[str, str], ...] = ()
    problems: tuple[str, ...] = ()
    retention: tuple[int, int] | None = None

    @property
    def shortens_retention(self) -> bool:
        if self.retention is None:
            return False
        before, after = self.retention
        return after > 0 and (before == 0 or after < before)


def _changes(before: dict, after: dict) -> tuple[tuple[str, str], ...]:
    result: list[tuple[str, str]] = []

    def visit(left: dict, right: dict, prefix: str) -> None:
        for key in sorted(left.keys() | right.keys(), key=str):
            name = prefix + redact_text(key)
            if key not in left or key not in right:
                value = right[key] if key in right else left[key]
                if not _is_sensitive_key(key) and isinstance(value, dict) and value:
                    visit({} if key in right else value, value if key in right else {}, name + ".")
                else:
                    result.append(("新增" if key in right else "删除", name))
            elif left[key] != right[key] or type(left[key]) is not type(right[key]):
                if not _is_sensitive_key(key) and isinstance(left[key], dict) and isinstance(right[key], dict):
                    visit(left[key], right[key], name + ".")
                else:
                    result.append(("修改", name))

    visit(before, after, "")
    return tuple(result)


def _type_conflicts(defaults: dict, local: dict, prefix: str = "") -> list[str]:
    problems: list[str] = []
    for key in sorted(defaults.keys() & local.keys(), key=str):
        expected, value = defaults[key], local[key]
        path = prefix + redact_text(key)
        if isinstance(expected, dict) and isinstance(value, dict):
            if not _is_sensitive_key(key):
                problems.extend(_type_conflicts(expected, value, path + "."))
        elif expected is not None and value is not None and type(expected) is not type(value):
            if {type(expected), type(value)} == {int, float}:
                continue
            problems.append(f"{path} 的类型与新版本默认值不一致，请先核对配置或明确替换。")
        elif isinstance(expected, (dict, list)) and value is None:
            problems.append(f"{path} 不能保留为空值，请先核对配置或明确替换。")
    return problems


def plan_config(
    source_root: Path, root: Path, policy: str, *, source_version: str, local_version: str,
) -> ConfigPlan:
    from run.infra import log_retention_from_config

    source, target = source_root / GLOBAL_CONFIG, root / GLOBAL_CONFIG
    regular_path(source_root, source)
    regular_path(root, target)
    before, source_hash = file_digest(target), file_digest(source)
    if source_hash is None:
        raise UpdateError(f"目标源码缺少必需配置：{GLOBAL_CONFIG}")
    defaults = read_yaml(source)
    source_schema = defaults.get("schema_version")
    if type(source_schema) is not int or source_schema < 1:
        raise UpdateError(f"目标源码的 {GLOBAL_CONFIG} 缺少有效 schema_version")
    local = read_yaml(target) if before is not None else {}
    problems: list[str] = []
    if policy == "replace" or before is None and policy == "add-missing":
        final, content = defaults, source.read_bytes()
    else:
        if before is None:
            problems.append(f"完全保留无法补建必需文件：{GLOBAL_CONFIG}")
        elif type(local.get("schema_version")) is not int or local["schema_version"] != source_schema:
            problems.append("全局配置 schema 不兼容，请先迁移配置或明确替换。")
        if policy == "add-missing":
            problems.extend(_type_conflicts(defaults, local))
        final, content = local, None
        if policy == "add-missing" and not problems:
            merged = merge_remote_defaults(defaults, local)
            assert isinstance(merged, dict)
            final = migrate_global_config_defaults(
                merged, source_json=defaults, target_json=local,
                source_version=source_version, target_version=local_version,
            )
            if final != local:
                content = yaml.safe_dump(final, allow_unicode=True, sort_keys=False).encode()

    cron = final.get("cron", {})
    if isinstance(cron, dict) and "log_retention_days" in cron:
        value = cron["log_retention_days"]
        if type(value) is not int or value < 0:
            problems.append("cron.log_retention_days 必须是非负整数；0 表示不限期。")
    market = final.get("store", {})
    if isinstance(market, dict) and "max_pending_tasks" in market:
        value = market["max_pending_tasks"]
        if type(value) is not int or not 1 <= value <= 64:
            problems.append("store.max_pending_tasks 须为 1～64 的整数。")

    return ConfigPlan(
        policy, before, source_hash, content, _changes(local, final), tuple(problems),
        (log_retention_from_config(local), log_retention_from_config(final)),
    )
