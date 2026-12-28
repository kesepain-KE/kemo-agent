"""Load plugin methods from SKILL.md and machine contracts from plugin.yaml."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

import yaml
from jsonschema import Draft202012Validator, SchemaError
from run.infra import BoundedReadCache

from run.config import (
    PromptRegistrationError,
    SkillDescriptor,
    natural_path_key,
    parse_skill_descriptor,
)

PLUGIN_META_FILENAME = "plugin.yaml"
TOOL_TIMEOUT_POLICIES = frozenset({"argument_or_default", "agent_runtime", "submission"})
TOOL_TIERS = frozenset({"default", "advanced", "admin"})
_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_manifest_cache = BoundedReadCache(max_entries=256, max_bytes=8 * 1024 * 1024, per_owner=128)


class PluginManifestError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class PluginManifest:
    descriptor: SkillDescriptor
    raw: dict[str, Any]
    tools: tuple[dict[str, Any], ...]
    legacy_tools: tuple[dict[str, Any], ...] = ()

    @property
    def tool(self) -> dict[str, Any]:
        """Top-level metadata (``name`` is always the plugin directory name)."""
        return self.raw

    @property
    def enabled(self) -> bool:
        return bool(self.raw["enabled"])


def _load_plugin_yaml(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.load(path.read_text("utf-8-sig"), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise PluginManifestError(f"无法读取插件元数据：{path}（{exc}）") from exc
    if not isinstance(raw, dict):
        raise PluginManifestError(f"插件元数据必须是映射：{path}")
    return raw


def _validate_common(raw: dict[str, Any], path: Path, title: str, *, require_input_schema: bool) -> None:
    required = ("name", "description", "version", "enabled", "entrypoint")
    if require_input_schema:
        required = (*required, "input_schema")
    missing = [name for name in required if name not in raw]
    if missing:
        raise PluginManifestError(f"插件工具定义缺少字段 {', '.join(missing)}：{path}")
    directory_name = path.parent.name
    if title != directory_name or raw.get("name") != directory_name:
        raise PluginManifestError(f"插件标题、工具名与目录名必须一致：{path}")
    if not isinstance(raw["description"], str) or not raw["description"].strip():
        raise PluginManifestError(f"插件 description 必须是非空字符串：{path}")
    if require_input_schema:
        _validate_input_schema(raw["input_schema"], path)
    if raw.get("origin", "builtin") not in ("builtin", "user"):
        raise PluginManifestError(f"插件 origin 必须是 builtin 或 user：{path}")
    if not isinstance(raw["version"], str) or not raw["version"].strip():
        raise PluginManifestError(f"插件 version 必须是非空字符串：{path}")
    if not isinstance(raw["enabled"], bool):
        raise PluginManifestError(f"插件 enabled 必须是布尔值：{path}")
    if "strict" in raw and not isinstance(raw["strict"], bool):
        raise PluginManifestError(f"插件 strict 必须是布尔值：{path}")
    _validate_permission(raw.get("permission", "write"), path)
    timeout_policy = raw.get("timeout_policy", "argument_or_default")
    if not isinstance(timeout_policy, str) or timeout_policy not in TOOL_TIMEOUT_POLICIES:
        raise PluginManifestError(
            f"插件 timeout_policy 必须是 {', '.join(sorted(TOOL_TIMEOUT_POLICIES))}：{path}"
        )
    execution_mode = raw.get("execution_mode", "process")
    if execution_mode not in {"process", "thread"}:
        raise PluginManifestError(
            f"插件 execution_mode 必须是 process 或 thread：{path}"
        )
    _validate_timeout_grace(raw.get("timeout_grace_seconds", 0), path)
    entrypoint = raw["entrypoint"]
    if not isinstance(entrypoint, str):
        raise PluginManifestError(f"插件 entrypoint 必须是字符串：{path}")
    _validate_entrypoint(entrypoint, path)


def _validate_input_schema(schema: Any, path: Path) -> None:
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise PluginManifestError(f"插件 input_schema 必须是 object JSON Schema：{path}")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise PluginManifestError(
            f"插件 input_schema 无效；null 类型需写成字符串 'null'：{path}（{exc.message}）"
        ) from exc


def _validate_permission(permission: Any, path: Path) -> None:
    if not isinstance(permission, str) or permission not in {
        "read", "write", "delete", "external"
    }:
        raise PluginManifestError(
            f"插件 permission 必须是 read、write、delete 或 external：{path}"
        )


def _validate_timeout_grace(value: Any, path: Path) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or value < 0
        or value > 30
    ):
        raise PluginManifestError(
            f"插件 timeout_grace_seconds 必须是 0..30 秒的数字：{path}"
        )


def _validate_entrypoint(entrypoint: str, path: Path) -> None:
    file_name, separator, function_name = entrypoint.partition(":")
    if not separator or not file_name or not function_name:
        raise PluginManifestError(f"插件 entrypoint 无效：{path}")
    entry_path = Path(file_name)
    if entry_path.is_absolute() or ".." in entry_path.parts:
        raise PluginManifestError(f"插件 entrypoint 不得跳出插件目录：{path}")
    try:
        (path.parent / entry_path).resolve().relative_to(path.parent.resolve())
    except ValueError as exc:
        raise PluginManifestError(f"插件 entrypoint 不得跳出插件目录：{path}") from exc


def _validate_plugin_tool(raw: dict[str, Any], path: Path, title: str) -> None:
    _validate_common(raw, path, title, require_input_schema=True)


def _tool_entry(
    raw: dict[str, Any], entry: Any, path: Path, index: int,
) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise PluginManifestError(f"插件 tools[{index}] 必须是映射：{path}")
    name = entry.get("name")
    if not isinstance(name, str) or not _TOOL_NAME_RE.fullmatch(name):
        raise PluginManifestError(f"插件 tools[{index}].name 必须是 snake_case 工具名：{path}")
    merged = {
        "name": name,
        "description": entry.get("description"),
        "version": entry.get("version", raw["version"]),
        "enabled": entry.get("enabled", raw["enabled"]),
        "origin": entry.get("origin", raw.get("origin", "builtin")),
        "permission": entry.get("permission", raw.get("permission", "write")),
        "execution_mode": entry.get("execution_mode", raw.get("execution_mode", "process")),
        "timeout_policy": entry.get("timeout_policy", raw.get("timeout_policy", "argument_or_default")),
        "timeout_grace_seconds": entry.get(
            "timeout_grace_seconds", raw.get("timeout_grace_seconds", 0)
        ),
        "strict": entry.get("strict", raw.get("strict", False)),
        "entrypoint": entry.get("entrypoint", raw.get("entrypoint")),
        "operation": entry.get("operation", name),
        "input_schema": entry.get("input_schema"),
        "output_schema": entry.get("output_schema"),
        "annotations": entry.get("annotations", {}),
        "result_policy": entry.get("result_policy", {}),
        "error_codes": entry.get("error_codes", []),
        "deprecation": entry.get("deprecation"),
        "tier": entry.get("tier", "default"),
    }
    missing = [field for field in (
        "description", "version", "enabled", "entrypoint", "input_schema"
    ) if merged.get(field) is None]
    if missing:
        raise PluginManifestError(
            f"插件工具 {name} 缺少字段 {', '.join(missing)}：{path}"
        )
    if not isinstance(merged["description"], str) or not merged["description"].strip():
        raise PluginManifestError(f"插件工具 {name} description 必须是非空字符串：{path}")
    if not isinstance(merged["version"], str) or not merged["version"].strip():
        raise PluginManifestError(f"插件工具 {name} version 必须是非空字符串：{path}")
    if not isinstance(merged["enabled"], bool):
        raise PluginManifestError(f"插件工具 {name} enabled 必须是布尔值：{path}")
    if not isinstance(merged["strict"], bool):
        raise PluginManifestError(f"插件工具 {name} strict 必须是布尔值：{path}")
    _validate_input_schema(merged["input_schema"], path)
    _validate_permission(merged["permission"], path)
    if merged["timeout_policy"] not in TOOL_TIMEOUT_POLICIES:
        raise PluginManifestError(
            f"插件工具 {name} timeout_policy 必须是 {', '.join(sorted(TOOL_TIMEOUT_POLICIES))}：{path}"
        )
    if merged["execution_mode"] not in {"process", "thread"}:
        raise PluginManifestError(f"插件工具 {name} execution_mode 必须是 process 或 thread：{path}")
    _validate_timeout_grace(merged["timeout_grace_seconds"], path)
    if not isinstance(merged["entrypoint"], str):
        raise PluginManifestError(f"插件工具 {name} entrypoint 必须是字符串：{path}")
    _validate_entrypoint(merged["entrypoint"], path)
    if not isinstance(merged["operation"], str) or not merged["operation"].strip():
        raise PluginManifestError(f"插件工具 {name} operation 必须是非空字符串：{path}")
    if not isinstance(merged["annotations"], dict):
        raise PluginManifestError(f"插件工具 {name} annotations 必须是对象：{path}")
    from run.tools.contracts import ToolAnnotations

    try:
        ToolAnnotations.from_mapping(merged["annotations"])
    except ValueError as exc:
        raise PluginManifestError(f"插件工具 {name} annotations 无效：{path}（{exc}）") from exc
    if merged["output_schema"] is not None:
        _validate_input_schema(merged["output_schema"], path)
    if not isinstance(merged["result_policy"], dict):
        raise PluginManifestError(f"插件工具 {name} result_policy 必须是对象：{path}")
    if not isinstance(merged["error_codes"], list) or not all(
        isinstance(item, str) for item in merged["error_codes"]
    ):
        raise PluginManifestError(f"插件工具 {name} error_codes 必须是字符串数组：{path}")
    if merged["deprecation"] is not None and not isinstance(merged["deprecation"], dict):
        raise PluginManifestError(f"插件工具 {name} deprecation 必须是对象或 null：{path}")
    if merged["tier"] not in TOOL_TIERS:
        raise PluginManifestError(f"插件工具 {name} tier 必须是 default/advanced/admin：{path}")
    return merged


def _parse_multi_tool(raw: dict[str, Any], path: Path, title: str) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    # Multi-tool manifests declare per-tool entrypoints; a top-level entrypoint
    # is an optional default.  Keep the directory-name identity for prompts.
    top = {**raw}
    top.setdefault("entrypoint", "")
    if not isinstance(top.get("description"), str) or not top["description"].strip():
        raise PluginManifestError(f"插件 description 必须是非空字符串：{path}")
    directory_name = path.parent.name
    if title != directory_name or top.get("name") != directory_name:
        raise PluginManifestError(f"插件标题、工具名与目录名必须一致：{path}")
    if not isinstance(top.get("version"), str) or not top["version"].strip():
        raise PluginManifestError(f"插件 version 必须是非空字符串：{path}")
    if not isinstance(top.get("enabled"), bool):
        raise PluginManifestError(f"插件 enabled 必须是布尔值：{path}")
    if top.get("origin", "builtin") not in ("builtin", "user"):
        raise PluginManifestError(f"插件 origin 必须是 builtin 或 user：{path}")
    _validate_permission(top.get("permission", "write"), path)
    if top.get("timeout_policy", "argument_or_default") not in TOOL_TIMEOUT_POLICIES:
        raise PluginManifestError(
            f"插件 timeout_policy 必须是 {', '.join(sorted(TOOL_TIMEOUT_POLICIES))}：{path}"
        )
    if top.get("execution_mode", "process") not in {"process", "thread"}:
        raise PluginManifestError(f"插件 execution_mode 必须是 process 或 thread：{path}")
    _validate_timeout_grace(top.get("timeout_grace_seconds", 0), path)
    if top.get("entrypoint"):
        _validate_entrypoint(str(top["entrypoint"]), path)
    entries = raw.get("tools")
    if not isinstance(entries, list) or not entries:
        raise PluginManifestError(f"插件 tools 必须是非空数组：{path}")
    tools = tuple(
        _tool_entry(top, entry, path, index)
        for index, entry in enumerate(entries)
    )
    names = [item["name"] for item in tools]
    if len(set(names)) != len(names):
        raise PluginManifestError(f"插件 tools 名称不得重复：{path}")
    return top, tools


def _parse_legacy(raw: dict[str, Any], path: Path, title: str) -> tuple[dict[str, Any], ...]:
    block = raw.get("legacy")
    if block is None:
        return ()
    if not isinstance(block, dict):
        raise PluginManifestError(f"插件 legacy 必须是映射：{path}")
    _validate_plugin_tool(block, path, title)
    legacy = copy.deepcopy(block)
    legacy.setdefault("permission", raw.get("permission", "write"))
    legacy.setdefault("execution_mode", raw.get("execution_mode", "process"))
    legacy.setdefault("timeout_policy", raw.get("timeout_policy", "argument_or_default"))
    legacy.setdefault("strict", raw.get("strict", False))
    legacy.setdefault("origin", raw.get("origin", "builtin"))
    legacy["deprecated"] = True
    return (legacy,)


def parse_plugin_manifest(path: Path, *, root: Path) -> PluginManifest:
    try:
        descriptor = parse_skill_descriptor(path, scope="plugins", root=root)
    except PromptRegistrationError as exc:
        raise PluginManifestError(str(exc)) from exc
    meta_path = path.parent / PLUGIN_META_FILENAME
    tool = _load_plugin_yaml(meta_path)
    if "tools" in tool:
        top, tools = _parse_multi_tool(tool, meta_path, descriptor.title)
        legacy_tools = _parse_legacy(tool, meta_path, descriptor.title)
        return PluginManifest(descriptor, top, tools, legacy_tools)
    _validate_plugin_tool(tool, meta_path, descriptor.title)
    legacy_tools = _parse_legacy(tool, meta_path, descriptor.title)
    return PluginManifest(descriptor, tool, (tool,), legacy_tools)


def discover_plugin_manifests(root: Path) -> tuple[PluginManifest, ...]:
    base = root / "plugins"
    if not base.is_dir():
        return ()
    paths = [
        path / "SKILL.md" for path in base.iterdir()
        if path.is_dir()
        and (path / "SKILL.md").is_file()
        and (path / PLUGIN_META_FILENAME).is_file()
    ]
    paths.sort(key=lambda item: natural_path_key(item.relative_to(base)))
    result = []
    for path in paths:
        meta = path.parent / PLUGIN_META_FILENAME
        version = tuple(
            (str(item.resolve()), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
            for item in (path, meta)
            for stat in (item.stat(),)
        )
        manifest, _ = _manifest_cache.get_or_load(
            (str(root), str(path)), lambda: parse_plugin_manifest(path, root=root),
            owner=str(root), ttl=300, version=version,
        )
        result.append(manifest)
    return tuple(result)
