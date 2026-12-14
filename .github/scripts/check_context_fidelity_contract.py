"""Offline round trips through Agent models and the Gateway's locked vendor models."""
import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

KEY = "kemo_context_fidelity"
FIELDS = ("id", "type", "content", "provider_state", "call_id", "name", "arguments", "arguments_raw")
AGENT = Path(__file__).resolve().parents[2]
TOOL = {"name": "lookup", "description": "Synthetic lookup", "parameters": {"type": "object"}}
THOUGHT = {"type": "reasoning", "id": "rs_fixture", "content": "SYNTHETIC_R1"}
CALL = {"type": "tool_call", "id": "call_fixture", "call_id": "callid_internal",
        "name": "lookup", "arguments": {"q": "A"}, "arguments_raw": '{ "q": "A" }'}
RESULT = {"type": "tool_result", "id": "result_fixture", "call_id": "callid_internal",
          "name": "lookup", "content": [{"type": "text", "text": "synthetic receipt for A"}]}
NATIVE = {"version": 1, "scope": "synthetic-scope",
          "turns": [{"reasoning_item_id": "rs_fixture", "tool_ids": {"callid_internal": "call_NATIVE_A"}}]}


def parse_at(root, module, values):
    program = """
import importlib, json, sys
module = importlib.import_module(sys.argv[1])
values = json.load(sys.stdin)
print(json.dumps([
    getattr(module, kind).model_validate(payload).model_dump(mode='json', exclude_none=True)
    for kind, payload in values
]))
"""
    check = subprocess.run([sys.executable, "-c", program, module], cwd=root,
                           input=json.dumps(values), text=True, capture_output=True, check=True)
    return json.loads(check.stdout)


def view(model):
    items = model.get("input", model.get("output", []))
    return model.get("extensions", {}), [{k: x[k] for k in FIELDS if k in x} for x in items]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--gateway", required=True, type=Path)
    gateway = parser.parse_args().gateway.resolve()
    lock = json.loads((gateway / "vendor/kemo-protocol.lock.json").read_text())
    digest = hashlib.sha256((gateway / "vendor" / lock["artifact"]).read_bytes()).hexdigest()
    assert digest == lock["sha256"]
    response = {"protocol_version": "2.0", "id": "resp_fixture", "request_id": "req_fixture",
                "model": "fixture", "status": "requires_action", "output": [THOUGHT, CALL],
                "extensions": {KEY: NATIVE}}
    request = {"protocol_version": "2.0", "request_id": "req_fixture", "model": "fixture",
               "tools": [TOOL], "input": [THOUGHT, CALL, RESULT], "extensions": {KEY: NATIVE}}
    opaque = {**response, "output": [{
        "type": "reasoning", "id": "rs_opaque", "provider_state": {
            "kind": "opaque", "data": "SYNTHETIC-BYTES", "provider": "fixture", "model": "fixture",
        }
    }, CALL], "extensions": {}}
    legacy = {**request, "input": [CALL, RESULT], "extensions": {}}
    values = [("KemoRequest", request), ("KemoResponse", response),
              ("KemoResponse", opaque), ("KemoRequest", legacy)]
    a = parse_at(AGENT, "provider.protocol.models", values)
    b = parse_at(gateway, "core.models", [(kind, item) for (kind, _), item in zip(values, a)])
    c = parse_at(AGENT, "provider.protocol.models", [(kind, item) for (kind, _), item in zip(values, b)])
    assert [view(i) for i in a] == [view(i) for i in b] == [view(i) for i in c]
    assert c[0]["extensions"][KEY] == NATIVE and c[1]["extensions"][KEY] == NATIVE
    assert c[2]["output"][0]["provider_state"]["data"] == "SYNTHETIC-BYTES"
    assert c[3]["extensions"] == {}
    print(f"Kemo 2.0 structural round trips: {len(values)}; Gateway vendor SHA256={digest}")
    print("Scope: model serialization and vendor lock, not native task or signed replay acceptance.")


if __name__ == "__main__":
    main()
