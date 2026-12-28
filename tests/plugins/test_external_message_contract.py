"""New external_message tool contracts and delivery status semantics."""
from __future__ import annotations

from pathlib import Path

import pytest

from plugins.external_message import tool as external_tool
from run.tools import ToolValidationError, discover_tools, validate_arguments
from tests.plugins.test_external_message_plugin import CapturingTransport

ROOT = Path(__file__).resolve().parents[2]


def _registry():
    from message.transport import TransportPolicy, TransportRegistry

    registry = TransportRegistry()
    transport = CapturingTransport()
    registered = registry.register(
        transport,
        TransportPolicy(capabilities=transport.capabilities, bound_user="alice"),
    )
    transport.start(lambda envelope: None, lambda component, exc: None)
    registered.state = "running"
    return registry, transport


def test_external_message_schemas_are_split_and_outbound():
    registry = discover_tools(ROOT, "alice")
    tools = {t.name: t for t in registry.enabled_tools() if t.plugin == "external_message"}
    assert set(tools) == {"send_message", "send_file"}
    for tool in tools.values():
        assert "action" not in tool.input_schema["properties"]
        assert tool.input_schema["additionalProperties"] is False
        assert tool.annotations.outbound is True
        assert tool.annotations.dedup_policy == "block"
    with pytest.raises(ToolValidationError):
        validate_arguments(tools["send_message"].input_schema, {
            "platform": "demo", "target": "t", "chat_type": "private",
        })
    with pytest.raises(ToolValidationError):
        validate_arguments(tools["send_file"].input_schema, {
            "platform": "demo", "target": "t", "chat_type": "private", "message": "x",
        })


def test_send_message_and_file_report_delivery_status(tmp_path):
    registry, transport = _registry()
    context = {"root": str(tmp_path), "user": "alice", "transport_registry": registry}
    sent = external_tool.send_message(
        "demo", "target-1", "private", "hello", context=context,
    )
    assert sent["ok"] is True and sent["operation"] == "send_message"
    assert sent["delivery_status"] == "confirmed"
    assert sent["platform"] == "demo" and sent["target"] == "target-1"
    assert sent["message_id"].startswith("out_") and len(transport.sent) == 1
    source = tmp_path / "users/alice/download/report.txt"
    source.parent.mkdir(parents=True)
    source.write_text("payload", encoding="utf-8")
    sent_file = external_tool.send_file(
        "demo", "group-1", "group", str(source), context=context,
    )
    assert sent_file["ok"] is True and sent_file["delivery_status"] == "confirmed"
    assert sent_file["operation"] == "send_file" and "file" in sent_file
    unconfirmed = external_tool.send_message(
        "demo", "target-1", "private", "hello", context={"root": str(tmp_path), "user": "alice"},
    )
    assert unconfirmed["ok"] is False and unconfirmed["delivery_status"] == "unconfirmed"
    assert unconfirmed["operation"] == "send_message" and isinstance(unconfirmed["error"], dict)
