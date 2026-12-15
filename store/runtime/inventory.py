"""Read the same installed component roots; never treat unmanaged files as removable."""

from __future__ import annotations

import logging

from pathlib import Path

from agents._runtime.schema import _load_manifest
from plugins.manifest import PluginManifestError, parse_plugin_manifest

from .contracts import SCOPES, StoreError, digest
from .packages import component_static, tree_root
from .state import guarded


def external_rows(root: Path, user: str, managed: set[str]):
    anchors = {"agent": "agent.json", "tool": "plugin.yaml", "skill": "SKILL.md", "sense": "module.yaml",
               "expand": "module.yaml", "message_route": "message.json"}
    rows = []
    for kind, anchor in anchors.items():
        for scope in SCOPES[kind]:
            base = guarded(root, tree_root(kind, scope, user))
            if not base.is_dir():
                continue
            for directory in sorted(base.iterdir(), key=lambda path: path.name.casefold()):
                name = directory.name
                target = directory.relative_to(root).as_posix()
                if target.casefold() in managed or name.startswith((".", "_")):
                    continue
                item = {"target": target, "name": name, "kind": kind, "scope": scope, "files": {}}
                try:
                    if not guarded(root, target + "/" + anchor).is_file():
                        continue
                    # Built-in tools are part of Kemo, not external installations.
                    if kind == "tool" and parse_plugin_manifest(directory / "SKILL.md", root=root).tool.get("origin") != "user":
                        continue
                    _, enabled = component_static(root, directory, item, user)
                    version = (_load_manifest(directory / anchor, source="user", root=root).version if kind == "agent"
                               else parse_plugin_manifest(directory / "SKILL.md", root=root).tool["version"] if kind == "tool" else "")
                except (StoreError, OSError, PluginManifestError) as error:
                    logging.getLogger(__name__).warning("inventory_read_failed kind=%s target_id=%s error_type=%s",
                                                        kind, digest(target.encode())[:16], type(error).__name__)
                    continue
                row = {"id": "external-" + digest(target.encode())[:32], "source_id": "local",
                       "package_id": name, "name": name, "version": version, "install_scope": scope,
                       "status": "installed", "ownership": "external", "kinds": [kind]}
                if enabled is not None and kind == "agent":
                    row["enabled"] = enabled
                rows.append(row)
    return rows
