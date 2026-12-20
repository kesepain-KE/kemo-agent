"""Request sizing guards and content-free fingerprints before Provider mapping."""

from __future__ import annotations


import hashlib
import json
from typing import Any

from provider.protocol.models import KemoRequest, ModelCapabilities
from run.cards import matching_input_count
from run.config import PromptBundle


def _encoded(value: Any) -> bytes:
    # Insertion order matters inside JSON tool results and arguments.
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), default=str
    ).encode("utf-8")


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def provider_request_diagnostic(
    request: KemoRequest,
    bundle: PromptBundle,
    *,
    iteration: int,
    attempt: int,
) -> dict[str, Any]:
    """Retain hashes/lengths, never prompts, tool data, credentials or state."""
    wire = request.model_dump(mode="json", exclude_none=True)
    system = request.system_prompt.encode("utf-8")
    tools = _encoded(wire.get("tools", []))
    controls = {
        key: value
        for key, value in wire.items()
        if key not in {
            "request_id", "parent_request_id", "attempt", "metadata", "extensions",
            "input", "system_prompt", "tools",
        }
    }
    prefix = hashlib.sha256()
    prefix.update(_encoded({"system_prompt": request.system_prompt, "tools": wire.get("tools", [])}))
    inputs: list[dict[str, Any]] = []
    missing_turns = 0
    has_reasoning = False
    previous = ""
    for index, item in enumerate(wire.get("input", [])):
        # These envelope fields are regenerated or enriched when history is
        # saved; they are not model text. Call IDs and actual content remain.
        value = {
            key: data
            for key, data in item.items()
            if key not in {"id", "status", "metadata", "extensions", "phase"}
        }
        # Live tool messages default to false while durable records explicitly
        # flag failures. Providers derive their text from content, not this flag.
        if value.get("type") == "tool_result":
            value.pop("is_error", None)
        kind = value.get("type")
        if kind == "reasoning":
            has_reasoning = True
        elif kind == "tool_call":
            if previous != "tool_call" and not has_reasoning:
                missing_turns += 1
            has_reasoning = False
        elif kind != "message" or value.get("role") != "assistant" or previous == "message":
            has_reasoning = False
        previous = kind
        encoded = _encoded(value)
        prefix.update(len(encoded).to_bytes(8, "big"))
        prefix.update(encoded)
        inputs.append({
            "index": index,
            "type": str(item.get("type") or ""),
            "bytes": len(encoded),
            "sha256": _digest(encoded),
            "prefix_sha256": prefix.hexdigest(),
        })
    return {
        "schema_version": 1,
        "scope": "agent_before_provider_mapping",
        "tool_turns_missing_reasoning": missing_turns,
        "reasoning_items": sum(item["type"] == "reasoning" for item in inputs),
        "reasoning_bytes": sum(item["bytes"] for item in inputs if item["type"] == "reasoning"),
        "native_replay_used": "kemo_context_fidelity" in request.extensions,
        "request_id": request.request_id,
        "iteration": iteration,
        "attempt": attempt,
        "system_prompt_sha256": _digest(system),
        "system_prompt_bytes": len(system),
        "tools_sha256": _digest(tools),
        "controls_sha256": _digest(_encoded(controls)),
        "input_prefix_sha256": prefix.hexdigest(),
        "inputs": inputs,
        "sections": {
            section.name: {
                "sha256": _digest(section.content.encode("utf-8")),
                "bytes": len(section.content.encode("utf-8")),
            }
            for section in bundle.sections
        },
    }


def append_request_diagnostic(records, request, bundle, *, iteration, attempt):
    """Intern unchanged, write-once fingerprints within this run, never across users."""
    row = provider_request_diagnostic(request, bundle, iteration=iteration, attempt=attempt)
    if records:
        previous = records[-1]
        count = matching_input_count(previous["inputs"], row["inputs"])
        row["inputs"][:count] = previous["inputs"][:count]
        if row["sections"] == previous["sections"]:
            row["sections"] = previous["sections"]
    records.append(row)


def record_provider_request_diagnostic(
    state: Any, request: KemoRequest, bundle: PromptBundle, iteration: int, attempt: int
) -> None:
    records = state.provider_request_diagnostics
    append_request_diagnostic(records, request, bundle, iteration=iteration, attempt=attempt)
    request.metadata["prompt_hash"] = records[-1]["system_prompt_sha256"]


def build_conversation_request(*, runtime, system_prompt, items, tools, max_output_tokens,
                               stream, reasoning_enabled, reasoning_effort,
                               capabilities: ModelCapabilities | None,
                               user, source, session_id, run_id, integration_id, snapshot_id,
                               iteration):
    from run.extensions import replay_extensions
    return KemoRequest.create(
        extensions=replay_extensions(capabilities) if reasoning_enabled else {},
        model=runtime["model"], system_prompt=system_prompt, input=items, tools=tools,
        stream=stream,
        parallel_tool_calls=capabilities is None or capabilities.tools.parallel_calls,
        generation={"max_output_tokens": max_output_tokens},
        reasoning=({"enabled": True, "effort": reasoning_effort, "return": "auto"}
                   if reasoning_enabled else {"enabled": False}),
        metadata={"capability": "conversation", "user": user, "source": source,
                  "session_id": session_id, "run_id": run_id,
                  "integration_id": integration_id, "snapshot_id": snapshot_id,
                  "iteration": iteration},
    )
