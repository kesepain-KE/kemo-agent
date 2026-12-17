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

    def enabled_tools(self, *, exclude: set[str] | None = None) -> list[ToolDefinition]:
        blocked = exclude or set()
        return [
            tool
            for tool in self.tools.values()
            if tool.enabled and tool.name not in blocked
        ]

    def schemas(self, *, exclude: set[str] | None = None) -> list[dict[str, Any]]:
        return [tool.openai_schema() for tool in self.enabled_tools(exclude=exclude)]

    def protocol_tools(self, *, exclude: set[str] | None = None):
        from provider.protocol.models import ToolDefinition as ProtocolTool
        return [ProtocolTool(
            name=tool.name, description=tool.description,
            parameters=copy.deepcopy(tool.input_schema), strict=tool.strict,
        ) for tool in self.enabled_tools(exclude=exclude)]

    def selected(self, names: set[str]) -> "ToolRegistry":
        selected = {
            name: tool
            for name, tool in self.tools.items()
            if name in names and tool.enabled
        }
        manifests = tuple(
            manifest
            for manifest in self.plugin_manifests
            if str(manifest.tool.get("name") or "") in selected
        )
        return ToolRegistry(selected, manifests)

    def get(self, name: str) -> ToolDefinition:
        tool = self.tools.get(name)
        if tool is None:
            raise ToolError(f"未知工具：{name}")
        if not tool.enabled:
            raise ToolError(f"工具已禁用：{name}")
        return tool


def _definition(manifest: PluginManifest) -> ToolDefinition:
    raw = manifest.tool
    return ToolDefinition(
        name=str(raw["name"]),
        description=str(raw["description"]),
        input_schema=raw["input_schema"],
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
    )


def discover_tools(root: Path, user: str) -> ToolRegistry:
    """Discover executable tools from paired SKILL.md and plugin.yaml files."""

    del user  # The executable-tool surface is intentionally user-independent.
    try:
        manifests = discover_plugin_manifests(root)
    except PluginManifestError as exc:
        raise ToolError(str(exc)) from exc
    tools = {manifest.tool["name"]: _definition(manifest) for manifest in manifests}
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
    names = set(registry.tools)
    if not source_policy.plugins.unrestricted:
        names &= set(source_policy.plugins.names)
    if not history_read_enabled:
        names.discard("history_search")
    from run.config import interactive_decisions_enabled
    if not interactive_decisions_enabled(config):
        names.discard("user_decision")
    if not allow_run_todo:
        names.discard("todo")
    configured_permissions = set(source_policy.plugin_permissions)
    if allowed_permissions is None:
        allowed_permissions = configured_permissions
    else:
        allowed_permissions &= configured_permissions
    if allowed_permissions is not None:
        unknown_permissions = allowed_permissions - _TOOL_PERMISSIONS
        if unknown_permissions:
            raise ToolError(
                f"未知工具权限级别：{', '.join(sorted(unknown_permissions))}"
            )
        names = {
            name for name in names
            if registry.tools[name].permission in allowed_permissions
        }
    return registry.selected(names)
