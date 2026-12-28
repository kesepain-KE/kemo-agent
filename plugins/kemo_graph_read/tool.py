"""Read-only Kemo Graph operation guide."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

_OPERATIONS = {
    "configuration_status",
    "libraries",
    "refresh",
    "status",
    "scan",
    "query",
    "documents",
    "jobs",
    "graph",
    "entities",
    "cache",
    "logs",
    "config",
    "update_status",
    "projects",
}


def _run_shared(
    action: str,
    *args: Any,
    context: dict[str, Any],
    **kwargs: Any,
) -> dict[str, Any]:
    root = Path(str(context.get("root") or Path.cwd())).resolve()
    implementation = root / "plugins" / "kemo_graph" / "tool.py"
    spec = importlib.util.spec_from_file_location(
        "_kemo_graph_shared_implementation",
        implementation,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Kemo Graph 共用操作实现不可用")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.run(action, *args, context=context, **kwargs)


def run(
    action: str,
    operation: str = "",
    *,
    context: dict[str, Any],
    **arguments: Any,
) -> dict[str, Any]:
    normalized_action = str(action or "").strip().casefold()
    if normalized_action != "operation_guide":
        if normalized_action not in {"overview", "libraries", "configuration_status"}:
            raise ValueError("kemo_graph_read 不支持该 action")
        return _run_shared(action, context=context)
    normalized_operation = str(operation or "").strip().casefold()
    if normalized_operation not in _OPERATIONS:
        raise ValueError(
            "kemo_graph_read 只接受只读 operation；读取 operations："
            + ", ".join(sorted(_OPERATIONS))
        )
    if normalized_operation == "documents" and arguments.get("document_action", "list") not in {
        "", "list", "content"
    }:
        raise ValueError("kemo_graph_read 的 documents 只允许 list / content")
    if normalized_operation == "entities" and arguments.get("entity_action", "get") not in {
        "", "get"
    }:
        raise ValueError("kemo_graph_read 的 entities 只允许 get")
    if normalized_operation == "cache" and arguments.get("cache_action", "list") not in {
        "", "list", "show"
    }:
        raise ValueError("kemo_graph_read 的 cache 只允许 list / show")
    if normalized_operation == "projects" and arguments.get("project_action", "list") not in {
        "", "list"
    }:
        raise ValueError("kemo_graph_read 的 projects 只允许 list")
    return _run_shared(
        "operation_guide",
        normalized_operation,
        context=context,
        **arguments,
    )


# ── 新模型契约入口 ────────────────────────────────────────────────


def _new_failure(operation: str, error: BaseException) -> dict[str, Any]:
    if isinstance(error, PermissionError):
        code, category, repair = "permission_denied", "permission_denied", "use_allowed_library_or_admin"
    elif isinstance(error, ValueError):
        code, category, repair = "invalid_arguments", "validation_error", "correct_arguments"
    else:
        code, category, repair = "graph_error", "tool_error", "inspect_graph_configuration"
    return {
        "ok": False,
        "operation": operation,
        "error": {"code": code, "category": category, "message": str(error), "repair_action": repair},
    }


def _new_result(operation: str, result: dict[str, Any]) -> dict[str, Any]:
    value = dict(result)
    value.pop("action", None)
    value["operation"] = operation
    return value


def _new_call(operation: str, action: str, context: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
    try:
        result = _run_shared(action, *args, context=context, **kwargs)
    except (PermissionError, ValueError, RuntimeError) as error:
        return _new_failure(operation, error)
    return _new_result(operation, result)


def _new_guide(operation: str, target: str, context: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return _new_call(operation, "operation_guide", context, target, **kwargs)


def graph_status(
    *,
    context: dict[str, Any],
    view: str = "configuration",
    library_ids: list[str] | None = None,
    job_id: str = "",
    limit: int | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    if view == "configuration":
        return _new_call("graph_status", "configuration_status", context)
    if view == "libraries":
        return _new_call("graph_status", "libraries", context)
    if view == "overview":
        return _new_call("graph_status", "overview", context)
    if view in {"service_status", "jobs"}:
        target = "jobs" if view == "jobs" else "status"
        return _new_guide(
            "graph_status", target, context,
            library_ids=library_ids, job_id=job_id, limit=limit,
        )
    return _new_failure("graph_status", ValueError("view 必须是 configuration/libraries/overview/service_status/jobs"))


def graph_query(
    query: str,
    *,
    context: dict[str, Any],
    mode: str = "hybrid",
    library_ids: list[str] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_guide(
        "graph_query", "query", context,
        query=query, mode=mode, library_ids=library_ids,
    )


def graph_documents(
    library_ids: list[str],
    *,
    context: dict[str, Any],
    document_action: str = "list",
    source_id: str = "",
    page: int = 1,
    page_size: int | None = None,
    project: str | None = None,
    search: str = "",
    graph_status: str = "",
    rag_status: str = "",
    include_summary: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_guide(
        "graph_documents", "documents", context,
        library_ids=library_ids, document_action=document_action,
        source_id=source_id, page=page, page_size=page_size,
        project=project, search=search, graph_status=graph_status,
        rag_status=rag_status, include_summary=include_summary,
    )


def graph_view(
    library_ids: list[str],
    *,
    context: dict[str, Any],
    graph_action: str = "full",
    page: int = 1,
    page_size: int | None = None,
    expected_revision: str = "",
    nodes_page: int | None = None,
    nodes_page_size: int = 100,
    node_id: str = "",
    depth: int = 2,
    direction: str = "both",
    edge_limit: int = 10000,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_guide(
        "graph_view", "graph", context,
        library_ids=library_ids, graph_action=graph_action,
        page=page, page_size=page_size, expected_revision=expected_revision,
        nodes_page=nodes_page, nodes_page_size=nodes_page_size,
        node_id=node_id, depth=depth, direction=direction, edge_limit=edge_limit,
    )


def graph_entity(
    library_ids: list[str],
    entity_kind: str,
    *,
    context: dict[str, Any],
    entity_action: str = "get",
    node_id: str = "",
    edge_id: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_guide(
        "graph_entity", "entities", context,
        library_ids=library_ids, entity_kind=entity_kind,
        entity_action=entity_action, node_id=node_id, edge_id=edge_id,
    )


def graph_cache(
    library_ids: list[str],
    *,
    context: dict[str, Any],
    cache_action: str = "list",
    cache_key: str = "",
    page: int = 1,
    page_size: int | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_guide(
        "graph_cache", "cache", context,
        library_ids=library_ids, cache_action=cache_action,
        cache_key=cache_key, page=page, page_size=page_size,
    )


def graph_logs(
    *,
    context: dict[str, Any],
    log_category: str = "internal",
    log_date: str = "",
    limit: int = 200,
    library_ids: list[str] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_guide(
        "graph_logs", "logs", context,
        library_ids=library_ids, log_category=log_category,
        log_date=log_date, limit=limit,
    )


def graph_projects(
    library_ids: list[str],
    *,
    context: dict[str, Any],
    project_action: str = "list",
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_guide(
        "graph_projects", "projects", context,
        library_ids=library_ids, project_action=project_action,
    )
