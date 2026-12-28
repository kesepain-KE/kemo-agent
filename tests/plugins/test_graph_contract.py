"""New graph read/write tool contracts, guide generation and admin boundaries."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from plugins.kemo_graph_read import tool as graph_read
from plugins.kemo_graph_write import tool as graph_write
from run.tools import ToolValidationError, discover_tools, validate_arguments

ROOT = Path(__file__).resolve().parents[2]


def _graph_context(tmp_path: Path, user: str = "alice") -> dict:
    shared = tmp_path / "plugins/kemo_graph/tool.py"
    shared.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "plugins/kemo_graph/tool.py", shared)
    config = tmp_path / "expand/global/kemo_graph/graph_config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({
        "schema_version": 2,
        "admin_users": ["alice"],
        "libraries": [{
            "id": "lib1", "display_name": "测试库", "enabled": True,
            "allowed_users": ["alice"], "source_roots": [],
        }],
    }), encoding="utf-8")
    return {"root": str(tmp_path), "user": user}


def test_graph_schemas_split_and_remove_aliases():
    registry = discover_tools(ROOT, "alice")
    read = {t.name: t for t in registry.enabled_tools() if t.plugin == "kemo_graph_read"}
    write = {t.name: t for t in registry.enabled_tools() if t.plugin == "kemo_graph_write"}
    assert set(read) == {
        "graph_status", "graph_query", "graph_documents", "graph_view",
        "graph_entity", "graph_cache", "graph_logs", "graph_projects",
    }
    assert {
        "graph_activate", "graph_sync", "graph_ingest", "graph_import",
        "graph_documents_write", "graph_cache_write", "graph_maintenance",
        "graph_projects_write", "graph_entity_write",
    } <= set(write)
    for tool in [*read.values(), *write.values()]:
        assert "action" not in tool.input_schema["properties"]
        assert tool.input_schema["additionalProperties"] is False
    maintenance = write["graph_maintenance"].input_schema
    assert "organize-graph" not in maintenance["properties"]["maintenance_action"]["enum"]
    assert "cleanup-recycle" not in maintenance["properties"]["maintenance_action"]["enum"]
    assert {"refresh", "scan", "organize_graph", "cleanup_recycle"} <= set(
        maintenance["properties"]["maintenance_action"]["enum"],
    )
    with pytest.raises(ToolValidationError):
        validate_arguments(read["graph_query"].input_schema, {})
    with pytest.raises(ToolValidationError):
        validate_arguments(read["graph_documents"].input_schema, {
            "library_ids": ["lib1"], "document_action": "content",
        })
    with pytest.raises(ToolValidationError):
        validate_arguments(read["graph_view"].input_schema, {
            "library_ids": ["lib1"], "graph_action": "neighborhood",
        })
    with pytest.raises(ToolValidationError):
        validate_arguments(write["graph_import"].input_schema, {
            "library_ids": ["lib1"],
        })
    with pytest.raises(ToolValidationError):
        validate_arguments(write["graph_documents_write"].input_schema, {
            "library_ids": ["lib1"], "document_action": "update", "source_id": "s1",
        })
    with pytest.raises(ToolValidationError):
        validate_arguments(write["graph_maintenance"].input_schema, {
            "library_ids": ["lib1"], "maintenance_action": "organize-graph",
        })


def test_graph_read_handlers_return_operation_and_guide(tmp_path):
    context = _graph_context(tmp_path)
    status = graph_read.graph_status(view="configuration", context=context)
    assert status["ok"] is True and status["operation"] == "graph_status"
    assert status["active"] is True and status["libraries"][0]["id"] == "lib1"
    query = graph_read.graph_query("hello", library_ids=["lib1"], context=context)
    assert query["ok"] is True and query["operation"] == "graph_query"
    assert query["tool"] == "expand_call" and query["arguments"]["command"] == "query"
    assert query["arguments"]["params"]["query"] == "hello"
    docs = graph_read.graph_documents(["lib1"], context=context)
    assert docs["arguments"]["command"] == "documents"
    view = graph_read.graph_view(["lib1"], graph_action="neighborhood", node_id="n1", context=context)
    assert view["arguments"]["command"] == "graph" and view["arguments"]["params"]["node_id"] == "n1"
    denied = graph_read.graph_query("hello", library_ids=["other"], context=context)
    assert denied["ok"] is False and denied["error"]["code"] == "permission_denied"


def test_graph_write_handlers_preserve_admin_and_confirm_boundaries(tmp_path):
    context = _graph_context(tmp_path)
    sync = graph_write.graph_sync(confirm_deletions=True, library_ids=["lib1"], context=context)
    assert sync["ok"] is True and sync["operation"] == "graph_sync"
    assert sync["arguments"]["command"] == "sync"
    assert sync["arguments"]["params"]["confirm_deletions"] is True
    ingest = graph_write.graph_ingest(["lib1"], paths=["a.md"], context=context)
    assert ingest["arguments"]["command"] == "ingest" and ingest["arguments"]["timeout"] == 3600
    imported = graph_write.graph_import(["lib1"], path="/tmp/a.md", context=context)
    assert imported["arguments"]["command"] == "import_file"
    uploaded = graph_write.graph_import(["lib1"], filename="a.md", content="body", context=context)
    assert uploaded["arguments"]["command"] == "upload"
    refreshed = graph_write.graph_maintenance(["lib1"], maintenance_action="refresh", context=context)
    assert refreshed["arguments"]["command"] == "refresh"
    cleaned = graph_write.graph_maintenance(
        ["lib1"], maintenance_action="cleanup_recycle", force=True, context=context,
    )
    assert cleaned["arguments"]["command"] == "maintenance"
    assert cleaned["arguments"]["params"]["force"] is True
    moved = graph_write.graph_documents_write(
        ["lib1"], "move", source_id="s1", project="p1", context=context,
    )
    assert moved["arguments"]["command"] == "documents"
    assert moved["arguments"]["params"]["action"] == "move"
    entity = graph_write.graph_entity_write(
        ["lib1"], "node", node_id="n1", context=context,
    )
    assert entity["arguments"]["command"] == "entities"
    assert entity["arguments"]["params"]["action"] == "delete"
    denied = graph_write.graph_sync(context=_graph_context(tmp_path, user="bob"))
    assert denied["ok"] is False and denied["error"]["code"] == "permission_denied"
