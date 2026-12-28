"""Retired model-tool names kept only for historical calls and recovery.

The model-visible catalog never advertises these names or their ``action``
parameters.  Legacy definitions are hidden in the registry and are scheduled
for removal by :data:`LEGACY_RETIREMENT`.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Mapping

from run.tools.contracts import ToolAnnotations


REMOVE_AFTER = "3.2.0"

# old tool name -> (new model-visible tools, removed action values)
LEGACY_RETIREMENT: dict[str, dict[str, Any]] = {
    "file": {
        "replaced_by": [
            "read_file", "write_file", "append_file", "edit_file", "edit_lines",
            "search_files", "find_files", "list_dir", "tree_dir", "file_info",
            "apply_patch", "move_path", "copy_path", "make_dir", "delete_path",
        ],
        "remove_after": REMOVE_AFTER,
    },
    "shell": {
        "replaced_by": [
            "exec", "process_read", "process_write", "process_status",
            "process_cancel", "process_resize",
        ],
        "remove_after": REMOVE_AFTER,
    },
    "network": {
        "replaced_by": ["http_request", "read_url"],
        "remove_after": REMOVE_AFTER,
    },
    "memory_manage": {
        "replaced_by": [
            "memory_search", "memory_get", "memory_add", "memory_update",
            "memory_archive", "memory_forget", "memory_maintain",
        ],
        "remove_after": REMOVE_AFTER,
    },
    "history_search": {
        "replaced_by": ["history_search", "history_list", "history_read"],
        "remove_after": REMOVE_AFTER,
    },
    "web_search": {
        "replaced_by": [
            "web_search", "web_extract", "web_crawl", "web_map", "web_research",
        ],
        "remove_after": REMOVE_AFTER,
    },
    "multimodal": {
        "replaced_by": [
            "analyze_image", "generate_image", "edit_image", "transcribe_audio",
            "generate_speech", "convert_speech", "analyze_video", "generate_video",
            "analyze_file",
        ],
        "remove_after": REMOVE_AFTER,
    },
    "subagent_dispatch": {
        "replaced_by": [
            "agent_spawn", "agent_status", "agent_result", "agent_guide",
            "agent_resume", "agent_cancel", "agent_split", "agent_list",
            "agent_define",
        ],
        "remove_after": REMOVE_AFTER,
    },
    "task_plan": {
        "replaced_by": [
            "plan_view", "plan_list", "plan_edit", "plan_revise_remaining",
            "plan_step_done", "plan_step_fail", "plan_step_retry",
            "plan_step_reset", "plan_step_skip", "plan_abort", "plan_approve",
            "plan_pause", "plan_resume",
        ],
        "remove_after": REMOVE_AFTER,
    },
    "task_time": {
        "replaced_by": [
            "schedule_list", "schedule_get", "schedule_history",
            "schedule_create", "schedule_update", "schedule_delete",
        ],
        "remove_after": REMOVE_AFTER,
    },
    "kemo_graph_read": {
        "replaced_by": [
            "graph_status", "graph_query", "graph_documents", "graph_view",
            "graph_entity", "graph_cache", "graph_logs", "graph_projects",
        ],
        "remove_after": REMOVE_AFTER,
    },
    "kemo_graph_write": {
        "replaced_by": [
            "graph_activate", "graph_sync", "graph_ingest", "graph_import",
            "graph_documents_write", "graph_cache_write",
            "graph_maintenance", "graph_projects_write",
        ],
        "remove_after": REMOVE_AFTER,
    },
    "external_message": {
        "replaced_by": ["send_message", "send_file"],
        "remove_after": REMOVE_AFTER,
    },
    "expand_creater": {
        "replaced_by": ["expand_list", "expand_create", "expand_validate"],
        "remove_after": REMOVE_AFTER,
    },
    "sense_creater": {
        "replaced_by": ["sense_list", "sense_create", "sense_validate"],
        "remove_after": REMOVE_AFTER,
    },
    "skill_creater": {
        "replaced_by": [
            "skill_list", "skill_get", "skill_validate",
            "skill_create", "skill_update", "skill_delete",
        ],
        "remove_after": REMOVE_AFTER,
    },
}

_FILE_LIVE_READ_ACTIONS = frozenset(
    {"exists", "hash", "list_dir", "read", "read_range", "search", "stat", "tree_dir"}
)
_LIVE_READ_ACTIONS = {
    "subagent_dispatch": frozenset({"list", "status"}),
    "shell": frozenset({"status", "read"}),
    "network": frozenset({"get", "read"}),
}
REEXECUTE_ACTIONS = {
    "file": _FILE_LIVE_READ_ACTIONS, **_LIVE_READ_ACTIONS,
    "memory_manage": frozenset({
        "query", "neighbors", "list", "get", "search_by_title",
        "search_by_content", "search_many", "sources",
    }),
    "store_manage": frozenset({"inspect"}),
    "task_time": frozenset({"list", "get", "history"}),
    "task_plan": frozenset({"view", "list", "pause", "resume"}),
    "subagent_dispatch": frozenset({"list", "status", "read_result"}),
    "user_decision": frozenset({"get"}),
    "todo": frozenset({"get"}),
    "expand_creater": frozenset({"list", "validate"}),
    "sense_creater": frozenset({"list", "validate"}),
    "skill_creater": frozenset({"list", "get", "validate"}),
    "multimodal": frozenset({
        "analyze_image", "transcribe_audio", "analyze_video", "analyze_file",
    }),
    "kemo_graph_write": frozenset({"operation_guide"}),
}
REEXECUTE_TOOLS = frozenset({
    "web_search", "history_search", "get_current_time",
    "attach_media", "wait_for_condition", "kemo_graph_read",
})
BLOCK_TOOLS = frozenset({"external_message"})
BLOCK_ACTIONS = {
    "file": frozenset({"write", "append", "edit", "copy", "move", "delete", "make_dir"}),
    "shell": frozenset({"run", "cancel", "write", "resize"}),
    "network": frozenset({"post", "put", "patch", "delete"}),
    "memory_manage": frozenset({"add", "edit", "delete", "forget", "maintain"}),
    "task_time": frozenset({"create", "update", "delete"}),
    "task_plan": frozenset({
        "edit", "revise_remaining", "retry_step", "reset_step", "skip_step",
        "step_done", "step_fail", "abort", "approve",
    }),
    "user_decision": frozenset({"ask", "close"}),
    "todo": frozenset({"create", "apply", "end"}),
    "store_manage": frozenset({"apply", "setup_progress", "complete_setup"}),
    "subagent_dispatch": frozenset({"create", "call", "resume", "split", "cancel", "guide"}),
    "multimodal": frozenset({
        "generate_image", "generate_speech", "generate_video",
        "edit_image", "convert_speech",
    }),
    "expand_creater": frozenset({"create"}),
    "sense_creater": frozenset({"create"}),
    "skill_creater": frozenset({"create", "update", "delete"}),
}

_LEGACY_COUPLED = frozenset({
    "todo", "task_time", "subagent_dispatch", "user_decision", "attach_media",
    "wait_for_condition",
})
_LEGACY_READ_ONLY_ACTION_TOOLS = frozenset({"file", "memory_manage"})
_LEGACY_COERCE_NUMERIC_FIELDS = frozenset({
    "limit", "offset", "page", "page_size", "max_bytes", "max_chars",
})


def legacy_dedup_policy(name: str, arguments: Mapping[str, Any] | None) -> str:
    if name == "expand_call":
        return "reexecute"
    args = arguments if isinstance(arguments, Mapping) else {}
    action = str(args.get("action") or "").strip().casefold()
    if name in REEXECUTE_TOOLS or action in REEXECUTE_ACTIONS.get(name, ()):
        return "reexecute"
    if name in BLOCK_TOOLS or action in BLOCK_ACTIONS.get(name, ()):
        return "block"
    return "block"


def legacy_is_independent_read_only_call(
    call: Any, definition: Any,
) -> bool:
    name = str(getattr(call, "name", "") or "").strip()
    if name in _LEGACY_COUPLED:
        return False
    if definition is None or not getattr(definition, "enabled", True):
        return False
    if getattr(definition, "permission", None) == "read":
        return True
    if getattr(call, "parse_error", None) is not None:
        return False
    arguments = getattr(call, "arguments", None)
    if not isinstance(arguments, Mapping):
        return False
    action = arguments.get("action")
    if name in _LEGACY_READ_ONLY_ACTION_TOOLS:
        return (
            isinstance(action, str)
            and action == action.strip().lower()
            and legacy_dedup_policy(name, {"action": action}) == "reexecute"
        )
    return False


def legacy_annotations(name: str, raw: Mapping[str, Any] | None = None) -> ToolAnnotations:
    raw = raw or {}
    return ToolAnnotations(
        shell_command=name == "shell",
        outbound=name == "external_message",
        live_thread_dependency=name == "subagent_dispatch",
        decision_tool=name == "user_decision",
        batch_coupled=name in _LEGACY_COUPLED,
        dedup_policy="reexecute" if name in REEXECUTE_TOOLS else "block",
        todo_batch_family="todo" if name == "todo" else "",
        extra={"legacy": True},
    )


def enrich_legacy_schema(name: str, schema: Mapping[str, Any]) -> dict[str, Any]:
    """Declare the old normalization explicitly on retired schemas only."""
    enriched = copy.deepcopy(dict(schema))
    properties = enriched.get("properties")
    if not isinstance(properties, dict):
        return enriched
    for field, rule in properties.items():
        if not isinstance(rule, dict):
            continue
        if field in _LEGACY_COERCE_NUMERIC_FIELDS:
            rule["x-kemo-coerce-from-string"] = True
    return enriched


def legacy_coerce_control(
    name: str,
    field: str,
    value: Any,
    rule: Mapping[str, Any],
    action: str,
) -> Any:
    """Reproduce retired action-specific control coercion inside the legacy adapter."""
    if not isinstance(value, str):
        return value
    status = name in ("subagent_dispatch", "shell") and action == "status"
    expected = rule.get("type")
    types = expected if isinstance(expected, list) else [expected]
    if field == "wait":
        if status and expected == "boolean" and value in ("true", "false"):
            return value == "true"
        return value
    if field in _LEGACY_COERCE_NUMERIC_FIELDS:
        if not types or any(item not in ("integer", "number", "null") for item in types):
            return value
        if (
            not value or len(value) > 15 or not value.isascii()
            or not value.replace(".", "", 1).isdecimal()
        ):
            return value
        try:
            number = json.loads(value)
        except ValueError:
            return value
        if "integer" in types and "number" not in types:
            return number if isinstance(number, int) and not isinstance(number, bool) else value
        return number if isinstance(number, (int, float)) and not isinstance(number, bool) else value
    if field != "timeout":
        return value
    if name != "shell" and not status:
        return value
    if not types or any(item not in ("integer", "number", "null") for item in types):
        return value
    if not (
        value.isascii() and value.isdecimal() and not value.startswith("0")
        and len(value) <= 5 and int(value) <= (60 if status else 86400)
    ):
        return value
    return int(value)
