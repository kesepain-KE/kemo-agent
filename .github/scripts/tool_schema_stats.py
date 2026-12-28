"""Measure model-visible tool contracts against the pre-refactor baseline.

Usage: python .github/scripts/tool_schema_stats.py [--base d5f9d437]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from run.tools import discover_tools  # noqa: E402


def compact_size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def strip_descriptions(node):
    if isinstance(node, dict):
        result = {}
        for key, item in node.items():
            if key == "description":
                continue
            if key in {"properties", "$defs"} and isinstance(item, dict):
                result[key] = {name: strip_descriptions(schema) for name, schema in item.items()}
            else:
                result[key] = strip_descriptions(item)
        return result
    if isinstance(node, list):
        return [strip_descriptions(item) for item in node]
    return node


def baseline(base: str):
    files = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", base, "plugins"],
        cwd=ROOT, text=True, encoding="utf-8",
    ).splitlines()
    import yaml

    rows = {}
    for relative in files:
        if not relative.endswith("/plugin.yaml"):
            continue
        raw = yaml.safe_load(subprocess.check_output(
            ["git", "show", f"{base}:{relative}"], cwd=ROOT, text=True, encoding="utf-8",
        ))
        if "input_schema" not in raw:
            continue
        rows[raw["name"]] = compact_size(raw["input_schema"])
    return rows


MAPPING = {
    "attach_media": ["attach_media"],
    "expand_call": ["expand_call"],
    "expand_creater": ["expand_list", "expand_create", "expand_validate"],
    "external_message": ["send_message", "send_file"],
    "file": [
        "read_file", "write_file", "append_file", "edit_file", "edit_lines",
        "search_files", "find_files", "list_dir", "tree_dir", "file_info",
        "apply_patch", "move_path", "copy_path", "make_dir", "delete_path",
    ],
    "get_current_time": ["get_current_time"],
    "history_search": ["history_search", "history_list", "history_read"],
    "kemo_graph_read": [
        "graph_status", "graph_query", "graph_documents", "graph_view",
        "graph_entity", "graph_cache", "graph_logs", "graph_projects",
    ],
    "kemo_graph_write": [
        "graph_activate", "graph_sync", "graph_ingest", "graph_import",
        "graph_documents_write", "graph_cache_write", "graph_maintenance",
        "graph_projects_write", "graph_entity_write",
    ],
    "memory_manage": [
        "memory_search", "memory_list", "memory_get", "memory_add",
        "memory_update", "memory_archive", "memory_forget", "memory_maintain",
    ],
    "multimodal": [
        "analyze_image", "generate_image", "edit_image", "transcribe_audio",
        "generate_speech", "convert_speech", "analyze_video", "generate_video",
        "analyze_file",
    ],
    "network": ["http_request", "read_url"],
    "sense_creater": ["sense_list", "sense_create", "sense_validate"],
    "shell": ["exec", "process_read", "process_write", "process_status", "process_cancel", "process_resize"],
    "skill_creater": ["skill_list", "skill_get", "skill_validate", "skill_create", "skill_update", "skill_delete"],
    "store_manage": ["store_manage"],
    "subagent_dispatch": [
        "agent_spawn", "agent_define", "agent_list", "agent_status",
        "agent_result", "agent_guide", "agent_resume", "agent_cancel", "agent_split",
    ],
    "task_plan": [
        "plan_view", "plan_list", "plan_edit", "plan_revise_remaining",
        "plan_step_done", "plan_step_fail", "plan_step_retry",
        "plan_step_reset", "plan_step_skip", "plan_abort",
        "plan_approve", "plan_pause", "plan_resume",
    ],
    "task_time": ["schedule_list", "schedule_get", "schedule_history", "schedule_create", "schedule_update", "schedule_delete"],
    "todo": ["todo"],
    "user_decision": ["user_decision"],
    "wait_for_condition": ["wait_for_condition"],
    "web_search": ["web_search", "web_extract", "web_crawl", "web_map", "web_research"],
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="d5f9d437")
    parser.add_argument("--markdown", action="store_true")
    args = parser.parse_args()
    base_rows = baseline(args.base)
    registry = discover_tools(ROOT, "alice")
    tools = registry.enabled_tools()
    by_plugin = defaultdict(list)
    for tool in tools:
        by_plugin[tool.plugin].append(tool)
    schema_total = sum(compact_size(tool.input_schema) for tool in tools)
    stripped_total = sum(compact_size(strip_descriptions(tool.input_schema)) for tool in tools)
    desc_total = sum(len(tool.description) for tool in tools)
    if args.markdown:
        print(f"baseline tools: {len(base_rows)}; baseline input_schema chars: {sum(base_rows.values())}")
        print(f"current tools: {len(tools)}; current input_schema chars: {schema_total}; "
              f"description-stripped floor: {stripped_total}; tool description chars: {desc_total}")
        print()
        print("| plugin | tools | schema chars | stripped floor | tool description chars |")
        print("|---|---:|---:|---:|---:|")
        for plugin in sorted(by_plugin, key=lambda key: -sum(compact_size(t.input_schema) for t in by_plugin[key])):
            group = by_plugin[plugin]
            print(
                f"| {plugin} | {len(group)} | "
                f"{sum(compact_size(t.input_schema) for t in group)} | "
                f"{sum(compact_size(strip_descriptions(t.input_schema)) for t in group)} | "
                f"{sum(len(t.description) for t in group)} |"
            )
        print()
        print("| old tool | new tools |")
        print("|---|---|")
        for old, new in MAPPING.items():
            print(f"| {old} | {', '.join(new)} |")
    else:
        print(json.dumps({
            "baseline": {"tools": len(base_rows), "schema_chars": sum(base_rows.values())},
            "current": {
                "tools": len(tools), "schema_chars": schema_total,
                "stripped_schema_chars": stripped_total,
                "tool_description_chars": desc_total,
                "by_plugin": {
                    plugin: {
                        "tools": len(group),
                        "schema_chars": sum(compact_size(t.input_schema) for t in group),
                        "stripped_schema_chars": sum(compact_size(strip_descriptions(t.input_schema)) for t in group),
                        "tool_description_chars": sum(len(t.description) for t in group),
                    }
                    for plugin, group in sorted(by_plugin.items())
                },
            },
        }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
