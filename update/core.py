"""Core-engine update board."""

from __future__ import annotations

import copy
import difflib
import json
from pathlib import Path
import yaml

from ._utils import (
    UpdateError,
    ask_choice,
    compare_versions,
    copy_file_safe,
    paths_differ,
    redact_json,
    read_json,
    read_yaml,
    sync_directory,
    sync_directory_except,
    write_json_atomic,
    write_yaml_atomic,
    yellow,
)
from .constants import KEMO_BRIDGE_EXPAND


MODULE_NAME = "core"

DIRECTORIES = (
    "run",
    "store/runtime",
    "provider",
    "template",
    "tests",
    "update",
)

CRON_DIRECTORY = "cron"
CRON_RUNTIME_DIRECTORY = "task_cron_system"
CRON_RUNTIME_FIELDS = {
    "next_run_at",
    "latest_run_at",
    "status",
}

RUNTIME_PRESERVING_DIRECTORIES = {
    "knowledge/global": (
        "kemo-graph-storage/",
        "classify.sqlite3",
        "classify.sql",
    ),
}

FILES = (
    "cli.py",
    "events.py",
    "setup.py",
    "update.py",
    "requirements.txt",
    "requirements-dev.txt",
    "config/global_soul.md",
    "kemo.yaml.example",
    "LICENSE",
    "kemo-agent.ico",
    "kemo-agent.jpg",
    "kemo-web-UI.png",
    "agents.md",
    "restart.py",
    "start_web.py",
    "user_create.py",
    "README_EN.md",
)

REGISTER_FILES = (
    "expand/global/register.py",
    "sense/register.py",
    "expand/share/register.py",
    "skills/register.py",
)

GATEWAY_STATUS_EXPAND = "expand/global/kemo_gateway_status"
GATEWAY_STATUS_EXPAND_FILES = (
    ".gitignore",
    "README.md",
    "gateway_config.example.json",
    "gateway_status.py",
    "data_update.py",
    "start_expand.py",
    "expand_control.md",
    "module/README.md",
    "module/panel.json",
)

KEMO_GRAPH_EXPAND = "expand/global/kemo_graph"
KEMO_GRAPH_EXPAND_FILES = (
    ".gitignore",
    "graph_config.example.json",
    "errors.py",
    "registry.py",
    "client.py",
    "library_sync.py",
    "library_content_operations.py",
    "library_document_operations.py",
    "library_operations.py",
    "library_status_operations.py",
    "graph_operations.py",
    "operations.py",
    "render.py",
    "scan_safety.py",
    "graph_core.py",
    "data_update.py",
    "start_expand.py",
    "expand_control.md",
    "module/README.md",
    "module/panel.json",
)
KEMO_GRAPH_OBSOLETE_FILES = (
    "sync_sources.py",
    "auto_maintenance.py",
    "auto_sync.py",
    "auto_ingest.py",
    "sync_state.json",
    "auto_update_state.json",
    "data/kemo_graph_status.json",
    "artifacts/kemo_graph_status.png",
)

KEMO_BRIDGE_EXPAND_FILES = (
    ".gitignore",
    "README.md",
    "admin_console.py",
    "admin_routes.py",
    "agent_routes.py",
    "app.py",
    "artifact_routes.py",
    "artifact_store.py",
    "auth.py",
    "bridge_auth.py",
    "bridge_client.py",
    "bridge_config.py",
    "bridge_events.py",
    "capabilities.py",
    "config.example.json",
    "conversation_routes.py",
    "credential_registry.py",
    "daemon.py",
    "data_update.py",
    "device_commands.py",
    "expand_control.md",
    "forensics.py",
    "initialize_config.py",
    "lifecycle.py",
    "manage_user.py",
    "mobile_files.py",
    "module/README.md",
    "module/panel.json",
    "module/workspace.json",
    "outbound_credentials.py",
    "panel_control.py",
    "payload_tools.py",
    "peer_store.py",
    "run_broker.py",
    "run_terminal.py",
    "start_expand.py",
    "token_usage.py",
    "ui/admin/admin.js",
    "ui/admin/index.html",
    "ui/admin/style.css",
    "ui/build.py",
    "ui/dist/admin.css",
    "ui/dist/admin.js",
    "ui/dist/index.html",
    "ui/dist/main.js",
    "ui/dist/style.css",
    "ui/index.html",
    "ui/src/main.js",
    "ui/src/style.css",
    "uploads.py",
    "upstream.py",
    "workbench.py",
    "workspace_actions.py",
)

BUILTIN_GLOBAL_EXPANDS = (
    (GATEWAY_STATUS_EXPAND, GATEWAY_STATUS_EXPAND_FILES, "gateway_config.json", ()),
    (
        KEMO_GRAPH_EXPAND,
        KEMO_GRAPH_EXPAND_FILES,
        "graph_config.json",
        KEMO_GRAPH_OBSOLETE_FILES,
    ),
    (KEMO_BRIDGE_EXPAND, KEMO_BRIDGE_EXPAND_FILES, "config.json", ()),
)


def _preserved_directory_differs(
    source: Path,
    target: Path,
    excludes: tuple[str, ...],
) -> bool:
    """Compare distributable files while ignoring runtime-owned directories."""

    excluded_names = {item.replace("\\", "/").rstrip("/") for item in excludes}

    def snapshot(root: Path) -> dict[str, bytes]:
        if not root.is_dir():
            return {}
        result: dict[str, bytes] = {}
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            relative = path.relative_to(root)
            if any(name in relative.parts for name in excluded_names):
                continue
            result[relative.as_posix()] = path.read_bytes()
        return result

    return snapshot(source) != snapshot(target)


def _yaml_diff(source: Path, target: Path) -> str:
    source_text = yaml.safe_dump(
        redact_json(read_yaml(source)),
        allow_unicode=True,
        sort_keys=True,
    ).splitlines()
    target_text = yaml.safe_dump(
        redact_json(read_yaml(target)),
        allow_unicode=True,
        sort_keys=True,
    ).splitlines()
    return "\n".join(
        difflib.unified_diff(
            target_text,
            source_text,
            fromfile="本地 config/global_config.yaml",
            tofile="远程 config/global_config.yaml",
            lineterm="",
        )
    )


def _merge_remote_defaults(source: object, target: object) -> object:
    """Add remote defaults recursively while preserving every local value."""

    if not isinstance(source, dict) or not isinstance(target, dict):
        return copy.deepcopy(target)
    merged = copy.deepcopy(source)
    for key, value in target.items():
        if key in merged:
            merged[key] = _merge_remote_defaults(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _root_version(root: Path) -> str:
    path = root / "version.json"
    if not path.is_file():
        return ""
    try:
        value = read_json(path).get("version")
    except (OSError, ValueError, UpdateError):
        return ""
    return str(value or "").strip()


def _migrate_global_config_defaults(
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


def _update_global_config(
    source_root: Path,
    target_root: Path,
    *,
    dry_run: bool,
    assume_yes: bool,
    replace_global_config: bool,
) -> tuple[bool, str]:
    source = source_root / "config" / "global_config.yaml"
    target = target_root / "config" / "global_config.yaml"
    if not source.is_file():
        return False, "源缺少 config/global_config.yaml"
    if not target.is_file():
        changed = copy_file_safe(source, target, dry_run=dry_run)
        return changed, "安装 config/global_config.yaml"
    if not paths_differ(source, target):
        return False, "config/global_config.yaml 无变化"

    source_json = read_yaml(source)
    target_json = read_yaml(target)
    source_schema = source_json.get("schema_version")
    target_schema = target_json.get("schema_version")
    if source_schema != target_schema:
        print(yellow(
            "global_config.yaml schema 版本不同: "
            f"本地={target_schema!r}, 远程={source_schema!r}"
        ))
        source_only = sorted(set(source_json) - set(target_json))
        target_only = sorted(set(target_json) - set(source_json))
        print(yellow("差异字段："))
        print(f"  远程新增顶层字段: {', '.join(source_only) if source_only else '无'}")
        print(f"  本地独有顶层字段: {', '.join(target_only) if target_only else '无'}")
        if not replace_global_config:
            raise UpdateError(
                "global_config.yaml schema 版本不同，无法安全自动合并。"
                "本轮更新已停止；请先审查差异，或在确认可以丢弃本地全局配置后使用 "
                "--replace-global-config。"
            )

    if replace_global_config:
        changed = copy_file_safe(source, target, dry_run=dry_run)
        return changed, "更新 config/global_config.yaml（已明确允许覆盖）"

    choice = ask_choice(
        "global_config.yaml 需要更新，请选择:",
        {
            "m": "合并远程新增默认值并保留本地值",
            "o": "覆盖为最新版本",
            "k": "完整保留本地版本",
            "d": "显示完整差异",
        },
        default="m",
        assume_yes=assume_yes,
    )
    if choice == "d":
        print(_yaml_diff(source, target) or "文件内容无可显示差异")
        choice = ask_choice(
            "查看差异后请选择:",
            {
                "m": "合并远程新增默认值并保留本地值",
                "o": "覆盖为最新版本",
                "k": "完整保留本地版本",
            },
            default="m",
            assume_yes=assume_yes,
        )
    if choice == "k":
        return False, "保留本地 config/global_config.yaml"
    if choice == "m":
        merged = _merge_remote_defaults(source_json, target_json)
        if not isinstance(merged, dict):
            raise UpdateError("Merged global configuration must be an object")
        merged = _migrate_global_config_defaults(
            merged,
            source_json=source_json,
            target_json=target_json,
            source_version=_root_version(source_root),
            target_version=_root_version(target_root),
        )
        if merged == target_json:
            return False, "config/global_config.yaml 无需补充默认值"
        if dry_run:
            print("[dry-run]  合并  config/global_config.yaml")
        else:
            write_yaml_atomic(target, merged)
        return True, "合并 config/global_config.yaml（保留本地值）"
    changed = copy_file_safe(source, target, dry_run=dry_run)
    return changed, "更新 config/global_config.yaml"


def _sync_cron_directory(
    source_root: Path,
    target_root: Path,
    *,
    dry_run: bool,
    details: list[str],
    warnings: list[str],
) -> bool:
    """Update Cron code while preserving system task runtime state.

    System task JSON files contain both a distributable definition and volatile
    scheduler fields.  Existing files keep their local ``next_run_at``,
    ``latest_run_at`` and ``status``; new source tasks are installed, and
    local-only tasks are not deleted by a source release.
    """

    source = source_root / CRON_DIRECTORY
    target = target_root / CRON_DIRECTORY
    if not source.is_dir():
        warnings.append("源缺少目录: cron/")
        return False
    changed = False
    if not target.is_dir() or _preserved_directory_differs(
        source, target, (f"{CRON_RUNTIME_DIRECTORY}/",)
    ):
        sync_directory(
            source,
            target,
            delete=True,
            excludes=(f"{CRON_RUNTIME_DIRECTORY}/",),
            dry_run=dry_run,
        )
        changed = True

    source_runtime = source / CRON_RUNTIME_DIRECTORY
    target_runtime = target / CRON_RUNTIME_DIRECTORY
    if not source_runtime.is_dir():
        warnings.append("源缺少目录: cron/task_cron_system/")
        return changed
    if not dry_run:
        target_runtime.mkdir(parents=True, exist_ok=True)
    for source_file in sorted(source_runtime.glob("*.json")):
        target_file = target_runtime / source_file.name
        try:
            source_data = read_json(source_file)
            target_data = read_json(target_file) if target_file.is_file() else {}
        except Exception as exc:
            warnings.append(f"Cron 文件读取失败: {source_file}: {exc}")
            continue
        merged = dict(source_data)
        for field in CRON_RUNTIME_FIELDS:
            if field in target_data:
                merged[field] = target_data[field]
        if target_file.is_file():
            try:
                current_data = read_json(target_file)
            except Exception:
                current_data = None
        else:
            current_data = None
        if current_data == merged:
            continue
        if dry_run:
            print(f"[dry-run]  更新 Cron 定义并保留运行状态  {target_file}")
        else:
            write_json_atomic(target_file, merged)
        changed = True
    if changed:
        details.append("更新 cron/（保留 task_cron_system 运行状态）")
    return changed


def _sync_directory_if_changed(
    source: Path,
    target: Path,
    relative: str,
    *,
    dry_run: bool,
    details: list[str],
    warnings: list[str],
) -> bool:
    if not source.is_dir():
        warnings.append(f"源缺少目录: {relative}/")
        return False
    if target.is_dir() and not paths_differ(source, target):
        return False
    sync_directory(source, target, delete=True, dry_run=dry_run)
    details.append(f"覆盖目录: {relative}/")
    return True


def _sync_file_if_changed(
    source_root: Path,
    target_root: Path,
    relative: str,
    *,
    dry_run: bool,
    details: list[str],
    warnings: list[str],
) -> bool:
    source = source_root / relative
    if not source.is_file():
        warnings.append(f"源缺少文件: {relative}")
        return False
    if not copy_file_safe(source, target_root / relative, dry_run=dry_run):
        return False
    details.append(f"覆盖文件: {relative}")
    return True


def _update_builtin_global_expand(
    source_root: Path,
    target_root: Path,
    *,
    relative: str,
    source_files: tuple[str, ...],
    config_file: str,
    obsolete_files: tuple[str, ...],
    dry_run: bool,
    details: list[str],
    warnings: list[str],
) -> bool:
    """Install one built-in Expand without overwriting local configuration or runtime data."""

    source = source_root / relative
    target = target_root / relative
    if not source.is_dir():
        warnings.append(f"源缺少目录: {relative}/")
        return False

    changed = False
    for name in source_files:
        if not (source / name).is_file():
            warnings.append(f"源缺少文件: {relative}/{name}")
            continue
        if copy_file_safe(source / name, target / name, dry_run=dry_run):
            changed = True

    # Built-in panel values are user-owned after first initialization.  Seed
    # newly introduced defaults for old source installations, but never
    # overwrite an operator's existing choices.
    source_panel_values = source / "module" / "panel.values.json"
    target_panel_values = target / "module" / "panel.values.json"
    if source_panel_values.is_file() and not target_panel_values.exists():
        if copy_file_safe(
            source_panel_values,
            target_panel_values,
            dry_run=dry_run,
        ):
            changed = True

    for name in obsolete_files:
        obsolete = target / name
        if not obsolete.is_file():
            continue
        if dry_run:
            print(f"[dry-run]  删除旧文件  {relative}/{name}")
        else:
            obsolete.unlink()
        changed = True

    source_manifest = source / "module.yaml"
    target_manifest = target / "module.yaml"
    if not source_manifest.is_file():
        warnings.append(f"源缺少文件: {relative}/module.yaml")
    else:
        manifest = read_yaml(source_manifest)
        # ``recent_update`` belongs to the deployment runtime, not the source
        # release.  Ignore an accidentally committed source timestamp on a
        # fresh install; an existing target value is copied below.
        manifest.pop("recent_update", None)
        config_path = target / config_file
        active = config_path.is_file()
        try:
            current = read_yaml(target_manifest) if target_manifest.is_file() else {}
        except Exception:
            current = {}
        if relative == KEMO_GRAPH_EXPAND:
            try:
                local_config = read_json(config_path)
            except Exception:
                local_config = {}
            admins = local_config.get("admin_users")
            libraries = local_config.get("libraries")
            active = (
                local_config.get("schema_version") == 2
                and isinstance(admins, list)
                and bool(admins)
                and all(isinstance(item, str) and item.strip() and item != "*" for item in admins)
                and isinstance(libraries, list)
                and any(isinstance(item, dict) and item.get("enabled", True) for item in libraries)
            )
        elif relative == KEMO_BRIDGE_EXPAND:
            # Preserve the local injection state even if configuration is
            # temporarily invalid. Bridge lifecycle still checks _activated.json
            # and readiness; installing source alone never activates it.
            active = current.get("input_open") is True
        manifest["input_open"] = active
        if current:
            if current.get("health") in {"正常", "异常"}:
                manifest["health"] = current["health"]
            recent_update = current.get("recent_update")
            if isinstance(recent_update, str) and recent_update.strip():
                manifest["recent_update"] = recent_update
        try:
            target_manifest_value = read_yaml(target_manifest) if target_manifest.is_file() else None
        except Exception:
            target_manifest_value = None
        if target_manifest_value != manifest:
            if dry_run:
                print(f"[dry-run]  更新  {relative}/module.yaml")
            else:
                write_yaml_atomic(target_manifest, manifest)
            changed = True

    source_input = source / "input_data.md"
    target_input = target / "input_data.md"
    if not source_input.is_file():
        warnings.append(f"源缺少文件: {relative}/input_data.md")
    elif relative == KEMO_GRAPH_EXPAND:
        if copy_file_safe(source_input, target_input, dry_run=dry_run):
            changed = True
    elif not target_input.is_file():
        if copy_file_safe(source_input, target_input, dry_run=dry_run):
            changed = True

    if changed:
        details.append(f"更新内置拓展: {relative}/（保留本地凭据与采集数据）")
    return changed


def _update_gateway_status_expand(
    source_root: Path,
    target_root: Path,
    *,
    dry_run: bool,
    details: list[str],
    warnings: list[str],
) -> bool:
    """Compatibility wrapper for callers that update only the gateway status Expand."""

    return _update_builtin_global_expand(
        source_root,
        target_root,
        relative=GATEWAY_STATUS_EXPAND,
        source_files=GATEWAY_STATUS_EXPAND_FILES,
        config_file="gateway_config.json",
        obsolete_files=(),
        dry_run=dry_run,
        details=details,
        warnings=warnings,
    )


def update(
    source_root: Path,
    target_root: Path,
    *,
    dry_run: bool = False,
    assume_yes: bool = False,
    replace_global_config: bool = False,
) -> dict:
    """Update core framework paths while preserving runtime-owned data."""
    details: list[str] = []
    warnings: list[str] = []
    changed = False

    for relative in DIRECTORIES:
        changed |= _sync_directory_if_changed(
            source_root / relative,
            target_root / relative,
            relative,
            dry_run=dry_run,
            details=details,
            warnings=warnings,
        )

    for relative in FILES:
        changed |= _sync_file_if_changed(
            source_root,
            target_root,
            relative,
            dry_run=dry_run,
            details=details,
            warnings=warnings,
        )

    readme_source = next(
        (name for name in ("README.md", "readme.md") if (source_root / name).is_file()),
        None,
    )
    if readme_source:
        changed |= _sync_file_if_changed(
            source_root,
            target_root,
            readme_source,
            dry_run=dry_run,
            details=details,
            warnings=warnings,
        )
    else:
        warnings.append("源缺少文件: README.md/readme.md")

    message_source = source_root / "message"
    if message_source.is_dir():
        sync_directory_except(
            message_source,
            target_root / "message",
            ["out/"],
            delete=True,
            dry_run=dry_run,
        )
        details.append("覆盖目录: message/（保留 out/）")
        changed = True
    else:
        warnings.append("源缺少目录: message/")

    for relative in REGISTER_FILES:
        changed |= _sync_file_if_changed(
            source_root,
            target_root,
            relative,
            dry_run=dry_run,
            details=details,
            warnings=warnings,
        )

    changed |= _sync_cron_directory(
        source_root,
        target_root,
        dry_run=dry_run,
        details=details,
        warnings=warnings,
    )

    for relative, excludes in RUNTIME_PRESERVING_DIRECTORIES.items():
        source = source_root / relative
        if not source.is_dir():
            warnings.append(f"源缺少目录: {relative}/")
            continue
        directory_changed = _preserved_directory_differs(
            source, target_root / relative, excludes
        )
        if not directory_changed:
            continue
        sync_directory(
            source,
            target_root / relative,
            delete=True,
            excludes=excludes,
            dry_run=dry_run,
        )
        details.append(
            f"覆盖目录: {relative}/（保留 {', '.join(excludes)}）"
        )
        changed = True

    for relative, source_files, config_file, obsolete_files in BUILTIN_GLOBAL_EXPANDS:
        changed |= _update_builtin_global_expand(
            source_root,
            target_root,
            relative=relative,
            source_files=source_files,
            config_file=config_file,
            obsolete_files=obsolete_files,
            dry_run=dry_run,
            details=details,
            warnings=warnings,
        )

    config_changed, config_detail = _update_global_config(
        source_root,
        target_root,
        dry_run=dry_run,
        assume_yes=assume_yes,
        replace_global_config=replace_global_config,
    )
    changed |= config_changed
    if config_detail.startswith("源缺少"):
        warnings.append(config_detail)
    else:
        details.append(config_detail)

    if warnings:
        status = "partial"
    elif changed:
        status = "ok"
    else:
        status = "skipped"
    return {
        "module": MODULE_NAME,
        "status": status,
        "details": details,
        "warnings": warnings,
    }
