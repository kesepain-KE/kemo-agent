"""New multimodal tool contracts: role isolation, schema validation and real analyze_image."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from plugins.multimodal import tool
from provider.schema import ChatResponse
from run.tools import ToolValidationError, discover_tools, validate_arguments
from tests.media_input_support import PNG, MediaProvider, make_root

ROOT = Path(__file__).resolve().parents[2]


def test_multimodal_schemas_are_split_by_responsibility():
    registry = discover_tools(ROOT, "alice")
    tools = {tool.name: tool for tool in registry.enabled_tools() if tool.plugin == "multimodal"}
    assert set(tools) == {
        "analyze_image", "generate_image", "edit_image", "transcribe_audio",
        "generate_speech", "convert_speech", "analyze_video", "generate_video",
        "analyze_file",
    }
    for item in tools.values():
        assert "action" not in item.input_schema["properties"]
        assert item.input_schema["additionalProperties"] is False
        assert item.input_schema["required"] == ["instruction"]
    assert tools["analyze_image"].annotations.read_only is True
    assert tools["generate_image"].annotations.read_only is False
    assert tools["generate_image"].annotations.dedup_policy == "block"
    assert tools["analyze_file"].annotations.dedup_policy == "reexecute"
    assert "asset_ids" not in tools["generate_image"].input_schema["properties"]
    assert "asset_roles" not in tools["generate_image"].input_schema["properties"]
    assert "asset_roles" not in tools["generate_video"].input_schema["properties"]
    assert "asset_roles" not in tools["convert_speech"].input_schema["properties"]
    assert set(tools["edit_image"].input_schema["properties"]["asset_roles"]["items"]["enum"]) == {
        "source", "mask", "reference", "style",
    }
    assert "voice" not in tools["analyze_image"].input_schema["properties"]
    assert "duration_seconds" not in tools["analyze_image"].input_schema["properties"]
    with pytest.raises(ToolValidationError):
        validate_arguments(tools["analyze_image"].input_schema, {"instruction": "inspect"})
    with pytest.raises(ToolValidationError):
        validate_arguments(tools["generate_image"].input_schema, {"instruction": "draw", "asset_ids": ["asset_a"]})
    with pytest.raises(ToolValidationError):
        validate_arguments(tools["generate_video"].input_schema, {"instruction": "make", "asset_roles": ["source"]})


def test_analyze_image_new_tool_returns_operation_and_analysis(tmp_path, monkeypatch):
    config, _ = make_root(tmp_path, provider_type="chat")
    config["multimodal_models"] = {"vision": "dedicated-vision"}
    (tmp_path / "config/global_config.yaml").write_text(json.dumps(config), encoding="utf-8")
    user_path = tmp_path / "users/alice/user_config.yaml"
    user_config = json.loads(user_path.read_text("utf-8"))
    user_config["multimodal_models"] = config["multimodal_models"]
    user_path.write_text(json.dumps(user_config), encoding="utf-8")
    provider = MediaProvider([ChatResponse(text="offline dedicated analysis")])
    monkeypatch.setattr(tool, "create_provider", Mock(return_value=provider))
    image = tmp_path / "users/alice/download/image.png"
    image.parent.mkdir(parents=True, exist_ok=True)
    image.write_bytes(PNG)
    result = tool.analyze_image(
        "inspect", paths=[str(image)],
        context={
            "root": str(tmp_path), "user": "alice", "source": "web",
            "session_id": "multimodal-contract", "uploaded_files": [],
        },
    )
    assert result["ok"] is True and result["operation"] == "analyze_image"
    assert result["analysis"] == result["text"] == "offline dedicated analysis"
