"""New network contracts: http_request/read_url and reader privacy boundary."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from run.tools import ToolValidationError, discover_tools, execute_tool, validate_arguments

ROOT = Path(__file__).resolve().parents[2]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/missing":
            body = b"not found"
            self.send_response(404)
        else:
            body = ("<html><body><p>" + "local content " * 200 + "</p></body></html>").encode("utf-8")
            self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length)
        body = json.dumps({"echo": data.decode("utf-8")}).encode("utf-8")
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


@pytest.fixture()
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture()
def tools(tmp_path):
    registry = discover_tools(ROOT, "alice")
    context = {
        "root": str(tmp_path), "user": "alice", "source": "cli",
        "session_id": "network-contract", "tool_timeout": 10,
    }

    def run(name: str, **arguments):
        tool = registry.get(name)
        validate_arguments(tool.input_schema, arguments)
        return execute_tool(tool, arguments, context=context, timeout=15)

    return run


def test_network_schema_is_split_and_strict():
    registry = discover_tools(ROOT, "alice")
    http = registry.get("http_request").input_schema
    read = registry.get("read_url").input_schema
    assert http["required"] == ["method", "url"]
    assert read["required"] == ["url"]
    assert "action" not in http["properties"] and "action" not in read["properties"]
    assert "method" not in read["properties"] and "body" not in read["properties"]
    assert "strategy" not in http["properties"]
    with pytest.raises(ToolValidationError):
        validate_arguments(http, {"method": "GET", "url": "http://127.0.0.1/", "body": "x"})
    with pytest.raises(ToolValidationError):
        validate_arguments(http, {"method": "TRACE", "url": "http://127.0.0.1/"})
    with pytest.raises(ToolValidationError):
        validate_arguments(read, {"url": "http://127.0.0.1/", "headers": {}})


def test_http_request_get_post_and_error_status(tools, server):
    result = tools("http_request", method="GET", url=f"{server}/page")
    assert result["ok"] is True and result["status"] == 200
    assert result["operation"] == "http_request" and result["final_url"] == f"{server}/page"
    assert isinstance(result["headers"], dict) and "local content" in result["body"]
    posted = tools(
        "http_request", method="POST", url=f"{server}/echo", body="hello",
        headers={"Content-Type": "text/plain"},
    )
    assert posted["ok"] is True and posted["status"] == 201
    assert posted["body"] == {"echo": "hello"}
    missing = tools("http_request", method="GET", url=f"{server}/missing")
    assert missing["ok"] is False and missing["status"] == 404
    assert missing["error"]["code"] == "http_status" and missing["error"]["status_code"] == 404
    assert missing["error"]["retryable"] is False
    truncated = tools("http_request", method="GET", url=f"{server}/page", max_bytes=1000)
    assert truncated["ok"] is True and truncated["truncated"] is True


def test_read_url_direct_markdown_and_private_reader_boundary(tools, server, monkeypatch):
    direct = tools("read_url", url=f"{server}/page", strategy="direct")
    assert direct["ok"] is True and direct["source"] == "direct"
    assert "local content" in direct["text"] and direct["final_url"] == f"{server}/page"
    assert direct["truncated"] is False
    markdown = tools("read_url", url=f"{server}/page", strategy="direct", format="markdown")
    assert markdown["ok"] is True and markdown["format"] == "markdown"
    assert markdown["markdown"] == markdown["text"]

    from plugins.network import tool as network
    called = []
    monkeypatch.setattr(network, "_read_reader", lambda *a, **k: called.append(a) or ("", False, ""))
    private = tools("read_url", url=f"{server}/page", strategy="reader")
    assert private["ok"] is False and not called
    assert private["error"]["code"] == "read_url_failed"
    assert "公网地址" in private["error"]["message"]
