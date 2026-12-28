"""New history tool contracts: search/list/read and cursor/anchor boundaries."""
from __future__ import annotations

from pathlib import Path

import pytest

from run.cards import CardStore
from run.tools import ToolValidationError, discover_tools, execute_tool, validate_arguments

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def history(tmp_path):
    (tmp_path / "users" / "alice").mkdir(parents=True)
    store = CardStore(tmp_path, "alice")
    store.ensure_session("web", "s1")
    store.append("web", "s1", "mixed", "user_text", {"text": "alpha needle line"})
    store.append("web", "s1", "mixed", "agent_text", {"text": "beta response"})
    registry = discover_tools(ROOT, "alice")
    context = {"root": str(tmp_path), "user": "alice", "source": "cli", "session_id": "history-contract"}

    def call(name: str, **arguments):
        tool = registry.get(name)
        validate_arguments(tool.input_schema, arguments)
        return execute_tool(tool, arguments, context=context, timeout=15)

    return call, registry


def test_history_schemas_are_split_and_strict(history):
    _, registry = history
    advertised = {tool.name: tool for tool in registry.enabled_tools() if tool.plugin == "history_search"}
    assert set(advertised) == {"history_search", "history_list", "history_read"}
    assert advertised["history_search"].input_schema["required"] == ["query"]
    assert "action" not in advertised["history_search"].input_schema["properties"]
    assert "anchor_card_id" not in advertised["history_search"].input_schema["properties"]
    assert "query" not in advertised["history_read"].input_schema["properties"]
    assert "match_mode" not in advertised["history_read"].input_schema["properties"]
    with pytest.raises(ToolValidationError):
        validate_arguments(advertised["history_search"].input_schema, {})
    with pytest.raises(ToolValidationError):
        validate_arguments(
            advertised["history_read"].input_schema,
            {"anchor_card_id": "card_x", "max_tool_chars": 200},
        )


def test_history_search_list_and_cursor_read(history):
    call, _ = history
    searched = call("history_search", query="needle")
    assert searched["ok"] is True and searched["operation"] == "history_search"
    assert searched["matches"] and searched["matches"][0]["snippet"] == "alpha needle line"
    assert "total" in searched and "next_cursor" in searched and "truncated" in searched
    listed = call("history_list", mode="list")
    assert listed["ok"] is True and listed["archives"]
    archive_id = listed["archives"][0]["archive_id"]
    dates = call("history_list", mode="dates")
    assert dates["ok"] is True and dates["dates"]
    first = call("history_read", archive_id=archive_id, limit=1)
    assert first["ok"] is True and first["operation"] == "history_read"
    assert first["next_cursor"]
    second = call("history_read", archive_id=archive_id, cursor=first["next_cursor"], limit=1)
    assert second["ok"] is True and second["messages"]


def test_history_anchor_read_and_tool_preview_boundary(history):
    call, _ = history
    searched = call("history_search", query="needle")
    card_id = searched["matches"][0]["card_id"]
    anchor = call("history_read", anchor_card_id=card_id, before=1, after=1)
    assert anchor["ok"] is True and anchor["mode"] == "anchor"
    assert anchor["anchor"]["card_id"] == card_id
    with_tools = call(
        "history_read", anchor_card_id=card_id, include_tools=True, max_tool_chars=200,
    )
    assert with_tools["ok"] is True
    bad = call("history_read", archive_id="", cursor="x")
    assert bad["ok"] is False and bad["error"]["code"] == "invalid_arguments"
