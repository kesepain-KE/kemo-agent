"""Write-only Kemo Graph operation guide."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

_OPERATIONS = {
    "activate",
    "initialize",
    "sync",
    "ingest",
    "upload",
    "import_file",
    "documents",
    "entities",
    "cache",
    "maintenance",
    "projects",
    "deactivate",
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
    if str(action or "").strip().casefold() != "operation_guide":
        raise ValueError("kemo_graph_write 只接受 operation_guide")
    normalized_operation = str(operation or "").strip().casefold()
    if normalized_operation not in _OPERATIONS:
        raise ValueError(
            "action 固定为 operation_guide；请通过必填的 operation 指定写入操作："
            + ", ".join(sorted(_OPERATIONS))
        )
    if normalized_operation == "documents" and arguments.get("document_action", "") not in {
        "update", "delete", "move"
    }:
        raise ValueError("kemo_graph_write 的 documents 只允许 update / delete / move")
    if normalized_operation == "entities" and arguments.get("entity_action", "") != "delete":
        raise ValueError("kemo_graph_write 的 entities 只允许 delete")
    if normalized_operation == "cache" and arguments.get("cache_action", "") != "clear":
        raise ValueError("kemo_graph_write 的 cache 只允许 clear")
    if normalized_operation == "projects" and arguments.get("project_action", "") != "create":
        raise ValueError("kemo_graph_write 的 projects 只允许 create")
    return _run_shared(
        "operation_guide",
        normalized_operation,
        context=context,
        **arguments,
    )


# ── 新模型契约入口 ────────────────────────────────────────────────


def _new_failure(operation: str, error: BaseException) -> dict[str, Any]:
    if isinstance(error, PermissionError):
        code, category, repair = "permission_denied", "permission_denied", "require_graph_admin_or_confirmation"
    elif isinstance(error, ValueError):
        code, category, repair = "invalid_arguments", "validation_error", "correct_arguments"
    else:
        code, category, repair = "graph_error", "tool_error", "inspect_graph_configuration"
    return {
        "ok": False,
        "operation": operation,
        "error": {"code": code, "category": category, "message": str(error), "repair_action": repair},
    }


def _new_guide(operation: str, target: str, context: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    try:
        result = _run_shared("operation_guide", target, context=context, **kwargs)
    except (PermissionError, ValueError, RuntimeError) as error:
        return _new_failure(operation, error)
    value = dict(result)
    value.pop("action", None)
    value["operation"] = operation
    return value


def graph_activate(
    *,
    context: dict[str, Any],
    mode: str = "activate",
    library_ids: list[str] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    if mode not in {"activate", "initialize", "deactivate"}:
        return _new_failure("graph_activate", ValueError("mode 必须是 activate/initialize/deactivate"))
    return _new_guide("graph_activate", mode, context, library_ids=library_ids)


def graph_sync(
    *,
    context: dict[str, Any],
    library_ids: list[str] | None = None,
    confirm_deletions: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_guide(
        "graph_sync", "sync", context,
        library_ids=library_ids, confirm_deletions=confirm_deletions,
    )


def graph_ingest(
    library_ids: list[str],
    *,
    context: dict[str, Any],
    paths: list[str] | None = None,
    mode: str = "both",
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_guide(
        "graph_ingest", "ingest", context,
        library_ids=library_ids, paths=paths, mode=mode,
    )


def graph_import(
    library_ids: list[str],
    *,
    context: dict[str, Any],
    path: str = "",
    filename: str = "",
    content: str = "",
    ingest_after_import: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    if path.strip():
        if filename.strip() or content.strip():
            return _new_failure(
                "graph_import", ValueError("path 与 filename/content 只能提供一组"),
            )
        return _new_guide(
            "graph_import", "import_file", context,
            library_ids=library_ids, path=path, ingest_after_import=ingest_after_import,
        )
    if not filename.strip() or not content.strip():
        return _new_failure(
            "graph_import", ValueError("需要 path 或同时提供 filename 与 content"),
        )
    return _new_guide(
        "graph_import", "upload", context,
        library_ids=library_ids, filename=filename, content=content,
    )


def graph_documents_write(
    library_ids: list[str],
    document_action: str,
    *,
    context: dict[str, Any],
    source_id: str = "",
    source_ids: list[str] | None = None,
    content: str = "",
    expected_content_hash: str = "",
    filename: str = "",
    project: str | None = None,
    expected_relative_path: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_guide(
        "graph_documents_write", "documents", context,
        library_ids=library_ids, document_action=document_action,
        source_id=source_id, source_ids=source_ids, content=content,
        expected_content_hash=expected_content_hash, filename=filename,
        project=project, expected_relative_path=expected_relative_path,
    )


def graph_cache_write(
    library_ids: list[str],
    *,
    context: dict[str, Any],
    cache_action: str = "clear",
    stale_only: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    if cache_action != "clear":
        return _new_failure("graph_cache_write", ValueError("cache_action 只允许 clear"))
    return _new_guide(
        "graph_cache_write", "cache", context,
        library_ids=library_ids, cache_action=cache_action, stale_only=stale_only,
    )


def graph_maintenance(
    library_ids: list[str],
    *,
    context: dict[str, Any],
    maintenance_action: str = "summarize",
    use_llm: bool = True,
    summarize: bool = True,
    force: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    normalized = str(maintenance_action or "").strip().casefold().replace("-", "_")
    if normalized in {"refresh", "scan"}:
        return _new_guide("graph_maintenance", normalized, context, library_ids=library_ids)
    if normalized not in {"summarize", "organize_graph", "cleanup_recycle"}:
        return _new_failure(
            "graph_maintenance",
            ValueError("maintenance_action 必须是 summarize/organize_graph/cleanup_recycle/refresh/scan"),
        )
    return _new_guide(
        "graph_maintenance", "maintenance", context,
        library_ids=library_ids, maintenance_action=normalized,
        use_llm=use_llm, summarize=summarize, force=force,
    )


def graph_projects_write(
    library_ids: list[str],
    name: str,
    *,
    context: dict[str, Any],
    project_action: str = "create",
    **kwargs: Any,
) -> dict[str, Any]:
    if project_action != "create":
        return _new_failure("graph_projects_write", ValueError("project_action 只允许 create"))
    return _new_guide(
        "graph_projects_write", "projects", context,
        library_ids=library_ids, project_action=project_action, name=name,
    )


def graph_entity_write(
    library_ids: list[str],
    entity_kind: str,
    *,
    context: dict[str, Any],
    entity_action: str = "delete",
    node_id: str = "",
    edge_id: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    if entity_action != "delete":
        return _new_failure("graph_entity_write", ValueError("entity_action 只允许 delete"))
    return _new_guide(
        "graph_entity_write", "entities", context,
        library_ids=library_ids, entity_kind=entity_kind,
        entity_action=entity_action, node_id=node_id, edge_id=edge_id,
    )
