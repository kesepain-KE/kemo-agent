"""New web_search tool contracts and parameter isolation."""
from __future__ import annotations

from pathlib import Path

import pytest

from plugins.web_search import tool as web_tool
from run.tools import ToolValidationError, discover_tools, validate_arguments

ROOT = Path(__file__).resolve().parents[2]


class FakeClient:
    def __init__(self):
        self.calls = []

    def search(self, **kwargs):
        self.calls.append(("search", kwargs))
        return {"answer": "summary", "results": [{"title": "one", "url": "https://e.test"}], "images": []}

    def extract(self, **kwargs):
        self.calls.append(("extract", kwargs))
        return {"results": [{"url": "https://e.test", "raw_content": "body"}], "failed_results": []}

    def crawl(self, **kwargs):
        self.calls.append(("crawl", kwargs))
        return {"results": [{"url": "https://e.test/a", "raw_content": "page"}], "failed_results": []}

    def map(self, **kwargs):
        self.calls.append(("map", kwargs))
        return {"results": ["https://e.test/a", "https://e.test/b"]}

    def research(self, **kwargs):
        self.calls.append(("research", kwargs))
        return {"request_id": "req-1", "status": "completed", "content": "report", "sources": []}

    def get_research(self, request_id):
        self.calls.append(("get_research", {"request_id": request_id}))
        return {"request_id": request_id, "status": "completed", "content": "report"}


def test_web_search_schemas_are_split_and_strict():
    registry = discover_tools(ROOT, "alice")
    tools = {tool.name: tool for tool in registry.enabled_tools() if tool.plugin == "web_search"}
    assert set(tools) == {"web_search", "web_extract", "web_crawl", "web_map", "web_research"}
    for tool in tools.values():
        assert "action" not in tool.input_schema["properties"]
        assert tool.input_schema["additionalProperties"] is False
    assert tools["web_search"].input_schema["required"] == ["query"]
    for name in ("web_extract", "web_crawl", "web_map"):
        assert tools[name].input_schema["required"] == ["urls"]
        assert "time_range" not in tools[name].input_schema["properties"]
    assert tools["web_research"].input_schema["required"] == ["input"]
    assert "max_depth" not in tools["web_search"].input_schema["properties"]
    with pytest.raises(ToolValidationError):
        validate_arguments(tools["web_search"].input_schema, {})
    with pytest.raises(ToolValidationError):
        validate_arguments(tools["web_extract"].input_schema, {"urls": []})


def test_web_search_tools_call_expected_tavily_operations(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(web_tool, "_get_client", lambda: client)
    context = {"tool_timeout": 60}
    search = web_tool.web_search("latest", context=context, max_results=3, answer="advanced")
    assert search["ok"] is True and search["operation"] == "web_search"
    assert client.calls[-1][0] == "search"
    assert client.calls[-1][1]["query"] == "latest" and client.calls[-1][1]["max_results"] == 3

    extract = web_tool.web_extract(["https://e.test/1", "https://e.test/2"], context=context, format="text")
    assert extract["ok"] is True and extract["operation"] == "web_extract"
    assert client.calls[-1][0] == "extract"
    assert client.calls[-1][1]["urls"] == ["https://e.test/1", "https://e.test/2"]

    crawl = web_tool.web_crawl("https://e.test", context={**context, "tool_timeout": 60}, max_depth=2)
    assert crawl["ok"] is True and crawl["operation"] == "web_crawl"
    assert client.calls[-1][0] == "crawl" and client.calls[-1][1]["max_depth"] == 2

    mapped = web_tool.web_map("https://e.test", context={**context, "tool_timeout": 60}, limit=5)
    assert mapped["ok"] is True and mapped["operation"] == "web_map"
    assert mapped["total"] == 2 and client.calls[-1][0] == "map"

    research = web_tool.web_research("topic", context={**context, "tool_timeout": 180}, model="pro")
    assert research["ok"] is True and research["operation"] == "web_research"
    assert research["report"] == "report" and client.calls[-1][0] == "research"
