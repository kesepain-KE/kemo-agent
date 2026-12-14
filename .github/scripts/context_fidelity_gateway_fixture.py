"""Serve the pinned Gateway on loopback with a strictly offline DeepSeek mock."""
import base64
import json
import os
from pathlib import Path
import socket
import sys

import httpx
import uvicorn

from api.server import create_app
from core.config import Settings
from gateway.transport import Transport
from tests.support.gateway import add_upstream, instance, key, mutate, register

ROOT = Path(sys.argv[1])
KEY = "kemo_context_fidelity"
SEEN = 0
EMPTY_FIRST = os.environ.get("KEMO_FIXTURE_EMPTY_FIRST") == "1"


def upstream(request):
    global SEEN
    if request.url.path.endswith("/models"):
        return httpx.Response(200, json={"data": [{"id": "remote"}]})
    if not request.url.path.endswith("/chat/completions"):
        return httpx.Response(400, json={"error": {"message": "fixture route"}})
    body = json.loads(request.content)
    messages = body["messages"]
    n = SEEN
    SEEN += 1
    for index in range(min(n, 2)):
        label = "AB"[index]
        native_id = f"call_NATIVE_{label}"
        thought = next((m for m in messages if any(
            call["id"] == native_id for call in m.get("tool_calls", [])
        )), None)
        result = next((m for m in messages if m.get("tool_call_id") == native_id), None)
        if (not thought or thought.get("reasoning_content") != ("" if EMPTY_FIRST and index == 0 else f"SYNTHETIC_{label}")
                or thought["tool_calls"][0]["function"]["arguments"] != '{ "value": "' + label + '" }'
                or not result or label not in result["content"]):
            return httpx.Response(400, json={"error": {"message": "fixture_native_state_mismatch"}})
    if n < 2:
        label = "AB"[n]
        message = {"reasoning_content": "" if EMPTY_FIRST and n == 0 else f"SYNTHETIC_{label}", "tool_calls": [{
            "id": f"call_NATIVE_{label}", "index": 0, "type": "function",
            "function": {"name": "echo", "arguments": '{ "value": "' + label + '" }'},
        }]}
        finish = "tool_calls"
    elif n == 2:
        message = {"content": "BOTH_COMPLETED"}  # final-only: reasoning need not be reusable
        finish = "stop"
    else:
        return httpx.Response(400, json={"error": {"message": "fixture_disallowed_extra_request"}})
    (ROOT / "request-count.txt").write_text(str(SEEN), encoding="utf-8")
    content = {"id": f"remote-{n}", "choices": [{
        "index": 0, "delta" if body.get("stream") else "message": message, "finish_reason": finish,
    }]}
    if body.get("stream"):
        return httpx.Response(200, text=f"data: {json.dumps(content)}\n\n",
                              headers={"content-type": "text/event-stream"})
    return httpx.Response(200, json=content)


class Env:
    @staticmethod
    def setenv(name, value):
        os.environ[name] = value


def main():
    with instance(ROOT, Env(), upstream) as (client, _app):
        add_upstream(client)
        assert mutate(client, "/upstreams/local", {"profile": {
            "thinking_mode": True, "native_replay": True,
        }}, method="PATCH").status_code == 200
        register(client, model="deepseek-fixture", capabilities={
            "streaming": True,
            "reasoning": {"supported": True, "efforts": ["high"], "returns": ["none", "content", "auto"]},
            "tools": {"function_calling": True, "parallel_calls": True},
            "extensions": {KEY: {"version": 1}},
        })
        token = key(client)["token"]
    os.environ["KEMO_MASTER_KEY"] = base64.b64encode(b"k" * 32).decode()
    app = create_app(Settings(), live_config_root=ROOT)
    app.state.registry.transport_factory = lambda: Transport(http_transport=httpx.MockTransport(upstream))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(64)
        (ROOT / "ready.json").write_text(json.dumps({"url": f"http://127.0.0.1:{sock.getsockname()[1]}",
                                                     "token": token}), encoding="utf-8")
        server.run(sockets=[sock])


if __name__ == "__main__":
    main()
