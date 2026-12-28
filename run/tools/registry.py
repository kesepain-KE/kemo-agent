"""Tool definitions, plugin discovery and source/permission filtering."""
from __future__ import annotations

import copy
import importlib.util
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from plugins.manifest import PluginManifest, PluginManifestError, discover_plugin_manifests
from run.config import MainAgentSourcePolicy
from run.tools.contracts import CONTRACT_VERSION, ToolAnnotations
from run.tools.errors import ToolError


_TOOL_PERMISSIONS = frozenset({"read", "write", "delete", "external"})


@dataclass(slots=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]
    version: str
    enabled: bool
    entrypoint: str
    source: str
    directory: Path
    strict: bool = False
    timeout_policy: str = "argument_or_default"
    timeout_grace_seconds: float = 0.0
    execution_mode: str = "thread"
    permission: str = "write"
    overrides: list[str] = field(default_factory=list)
    _callable: Callable[..., Any] | None = field(default=None, repr=False)
    _loaded_from_entrypoint: bool = field(default=False, init=False, repr=False)
    operation: str = ""
    advertised: bool = True
    legacy: bool = False
    annotations: ToolAnnotations = field(default_factory=ToolAnnotations)
    output_schema: dict[str, Any] | None = None
    result_policy: dict[str, Any] = field(default_factory=dict)
    error_codes: list[str] = field(default_factory=list)
    deprecation: dict[str, Any] | None = None
    tier: str = "default"
    plugin: str = ""
    contract_version: str = ""

    def openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema,
                "strict": self.strict,
            },
        }

    def load_callable(self) -> Callable[..., Any]:
        if self._callable is not None:
            return self._callable
        file_name, separator, function_name = self.entrypoint.partition(":")
        if not separator or not file_name or not function_name:
            raise ToolError(f"工具 {self.name} entrypoint 无效：{self.entrypoint}")
        module_path = self.directory / file_name
        if not module_path.is_file():
            raise ToolError(f"工具 {self.name} 入口文件不存在：{module_path}")
        module_name = f"kemo_tool_{self.name}_{uuid.uuid4().hex}"
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        if spec is None or spec.loader is None:
            raise ToolError(f"无法加载工具模块：{module_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(module_name, None)
        function = getattr(module, function_name, None)
        if not callable(function):
            raise ToolError(f"工具 {self.name} 入口不可调用：{self.entrypoint}")
        self._callable = function
        self._loaded_from_entrypoint = True
        return function


@dataclass(slots=True)
class ToolRegistry:
    tools: dict[str, ToolDefinition]
    plugin_manifests: tuple[PluginManifest, ...] = ()

    def advertised_tools(self, *, exclude: set[str] | None = None) -> list[ToolDefinition]:
        blocked = exclude or set()
        return [
            tool
            for tool in self.tools.values()
            if tool.enabled and tool.advertised and tool.name not in blocked
        ]

    def enabled_tools(self, *, exclude: set[str] | None = None) -> list[ToolDefinition]:
        return self.advertised_tools(exclude=exclude)

    def schemas(self, *, exclude: set[str] | None = None) -> list[dict[str, Any]]:
        return [tool.openai_schema() for tool in self.enabled_tools(exclude=exclude)]

    def protocol_tools(self, *, exclude: set[str] | None = None):
        from provider.protocol.models import ToolDefinition as ProtocolTool
        return [ProtocolTool(
            name=tool.name, description=tool.description,
            parameters=copy.deepcopy(tool.input_schema), strict=tool.strict,
        ) for tool in self.enabled_tools(exclude=exclude)]

    def selected(self, names: set[str]) -> "ToolRegistry":
        selected: dict[str, ToolDefinition] = {}
        for name, tool in self.tools.items():
            if not tool.enabled:
                continue
            if name in names or (tool.plugin and tool.plugin in names):
                selected[name] = tool
        manifests = tuple(
            manifest
            for manifest in self.plugin_manifests
            if (
                str(manifest.tool.get("name") or "") in names
                or any(str(item.get("name") or "") in selected for item in manifest.tools)
                or any(str(item.get("name") or "") in selected for item in manifest.legacy_tools)
            )
        )
        return ToolRegistry(selected, manifests)

    def get(self, name: str) -> ToolDefinition:
        return self.resolve(name)

    def resolve(
        self, name: str, arguments: dict[str, Any] | None = None,
    ) -> ToolDefinition:
        tool = self.tools.get(name)
        legacy = self.tools.get(f"__legacy__{name}")
        if legacy is None and tool is not None and not tool.advertised:
            legacy = tool
        if (
            legacy is not None
            and isinstance(arguments, dict)
            and "action" in arguments
            and isinstance(legacy.input_schema.get("properties"), dict)
            and "action" in legacy.input_schema["properties"]
        ):
            tool = legacy
        if tool is None:
            tool = legacy
        if tool is None:
            raise ToolError(f"未知工具：{name}")
        if not tool.enabled:
            raise ToolError(f"工具已禁用：{name}")
        return tool


def _definition_from_tool(
    manifest: PluginManifest, raw: dict[str, Any], *, legacy: bool, multi: bool,
) -> ToolDefinition:
    name = str(raw["name"])
    annotations = ToolAnnotations.from_mapping(raw.get("annotations") or {})
    if legacy:
        from run.tools.legacy import enrich_legacy_schema, legacy_annotations

        annotations = legacy_annotations(name, raw)
        input_schema = enrich_legacy_schema(name, raw["input_schema"])
        operation = ""
        contract_version = ""
    else:
        input_schema = raw["input_schema"]
        operation = str(raw.get("operation") or "")
        contract_version = str(raw.get("contract_version") or (CONTRACT_VERSION if multi else ""))
    return ToolDefinition(
        name=name,
        description=str(raw["description"]),
        input_schema=input_schema,
        version=str(raw["version"]),
        enabled=bool(raw["enabled"]),
        entrypoint=str(raw["entrypoint"]),
        source="plugins",
        directory=manifest.descriptor.path.parent,
        strict=bool(raw.get("strict", False)),
        timeout_policy=str(raw.get("timeout_policy") or "argument_or_default"),
        timeout_grace_seconds=float(raw.get("timeout_grace_seconds") or 0),
        execution_mode=str(raw.get("execution_mode") or "process"),
        permission=str(raw.get("permission") or "write"),
        operation=operation,
        advertised=not legacy,
        legacy=legacy,
        annotations=annotations,
        output_schema=raw.get("output_schema"),
        result_policy=dict(raw.get("result_policy") or {}),
        error_codes=[str(item) for item in (raw.get("error_codes") or [])],
        deprecation=raw.get("deprecation"),
        tier=str(raw.get("tier") or "default"),
        plugin=manifest.descriptor.title,
        contract_version=contract_version,
    )


def _definition(manifest: PluginManifest) -> ToolDefinition:
    raw = manifest.tool
    return _definition_from_tool(manifest, raw, legacy=False, multi=False)


def _definitions(manifest: PluginManifest) -> list[ToolDefinition]:
    multi = "tools" in manifest.raw
    result = [
        _definition_from_tool(manifest, raw, legacy=False, multi=multi)
        for raw in manifest.tools
    ]
    result.extend(
        _definition_from_tool(manifest, raw, legacy=True, multi=multi)
        for raw in manifest.legacy_tools
    )
    return result


def discover_tools(root: Path, user: str) -> ToolRegistry:
    """Discover executable tools from paired SKILL.md and plugin.yaml files."""

    del user  # The executable-tool surface is intentionally user-independent.
    try:
        manifests = discover_plugin_manifests(root)
    except PluginManifestError as exc:
        raise ToolError(str(exc)) from exc
    tools: dict[str, ToolDefinition] = {}
    for manifest in manifests:
        for definition in _definitions(manifest):
            key = definition.name
            if definition.legacy and key in tools:
                key = f"__legacy__{definition.name}"
            if key in tools:
                raise ToolError(f"工具名重复：{definition.name}")
            tools[key] = definition
    return ToolRegistry(tools, manifests)


def apply_runtime_tool_policy(
    registry: ToolRegistry,
    config: dict[str, Any],
    *,
    allowed_permissions: set[str] | None = None,
    allow_run_todo: bool = False,
) -> ToolRegistry:
    """Apply global runtime switches that control individual registered tools."""

    source_policy = MainAgentSourcePolicy.from_config(config)
    memory = config.get("memory") or {}
    if not isinstance(memory, dict):
        raise ToolError("memory 配置必须是对象")
    history_read_enabled = memory.get("history_read_enabled", True)
    if not isinstance(history_read_enabled, bool):
        raise ToolError("memory.history_read_enabled 必须是布尔值")
    from run.config import interactive_decisions_enabled
    decisions_enabled = interactive_decisions_enabled(config)
    policy_names = (
        None if source_policy.plugins.unrestricted
        else set(source_policy.plugins.names)
    )
    configured_permissions = set(source_policy.plugin_permissions)
    if allowed_permissions is None:
        permissions = configured_permissions
    else:
        permissions = allowed_permissions & configured_permissions
    if permissions is not None:
        unknown_permissions = permissions - _TOOL_PERMISSIONS
        if unknown_permissions:
            raise ToolError(
                f"未知工具权限级别：{', '.join(sorted(unknown_permissions))}"
            )
    names: set[str] = set()
    for name, tool in registry.tools.items():
        if policy_names is not None and name not in policy_names and tool.plugin not in policy_names:
            continue
        if not history_read_enabled and (
            name in {"history_search", "history_list", "history_read"}
            or tool.plugin == "history_search"
        ):
            continue
        if not decisions_enabled and (
            name == "user_decision" or tool.plugin == "user_decision"
        ):
            continue
        if not allow_run_todo and (name == "todo" or tool.plugin == "todo"):
            continue
        if permissions is not None and tool.permission not in permissions:
            continue
        names.add(name)
    return registry.selected(names)
