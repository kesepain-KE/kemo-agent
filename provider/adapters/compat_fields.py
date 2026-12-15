from __future__ import annotations

import re
import uuid
from typing import Any

from provider.protocol.enums import MeasurementMode
from provider.protocol.errors import CapabilityError
from provider.protocol.models import Annotation, Measurement, MessageLogprobs, Usage
from provider.schema import Usage as ChatUsage


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _unique_id(value: Any, prefix: str, used: set[str]) -> str:
    """Keep valid Kemo IDs; map external IDs to collision-free internal IDs."""
    candidate = str(value or "")
    if (
        not candidate.startswith(f"{prefix}_")
        or candidate in used
        or len(candidate) > 128
        or re.fullmatch(r"[A-Za-z0-9_-]+", candidate[len(prefix) + 1 :]) is None
    ):
        candidate = _id(prefix)
        while candidate in used:
            candidate = _id(prefix)
    used.add(candidate)
    return candidate


def _protocol_usage_from_chat(value: ChatUsage) -> Usage:
    extras = dict(value.extra or {})
    reported_fields = extras.pop("reported_fields", None)
    measurement_data = extras.pop("measurement", None)
    prompt_details = extras.get("prompt_tokens_details")
    completion_details = extras.get("completion_tokens_details")
    prompt_details = prompt_details if isinstance(prompt_details, dict) else {}
    completion_details = completion_details if isinstance(completion_details, dict) else {}
    cached = next(
        (
            extras.get(key)
            for key in (
                "cached_tokens",
                "cached_prompt_tokens",
                "cache_read_input_tokens",
                "prompt_cache_hit_tokens",
            )
            if extras.get(key) is not None
        ),
        None,
    )
    if cached is None:
        cached = prompt_details.get("cached_tokens")
    reasoning = extras.get("reasoning_tokens")
    if reasoning is None:
        reasoning = completion_details.get("reasoning_tokens")
    audio_input = prompt_details.get("audio_tokens", extras.get("audio_input_tokens"))
    audio_output = completion_details.get("audio_tokens", extras.get("audio_output_tokens"))
    accepted = completion_details.get(
        "accepted_prediction_tokens", extras.get("accepted_prediction_tokens")
    )
    rejected = completion_details.get(
        "rejected_prediction_tokens", extras.get("rejected_prediction_tokens")
    )
    mode = (
        MeasurementMode.ESTIMATED
        if value.estimated
        else MeasurementMode.PROVIDER
    )
    exact_fields = [] if value.estimated else (
        list(reported_fields) if isinstance(reported_fields, list) else [
            "input_tokens", "output_tokens", "total_tokens"
        ]
    )
    input_tokens = (
        max(0, int(value.prompt_tokens))
        if value.prompt_tokens is not None and (
            value.estimated or "input_tokens" in exact_fields
        ) else None
    )
    output_tokens = (
        max(0, int(value.completion_tokens))
        if value.completion_tokens is not None and (
            value.estimated or "output_tokens" in exact_fields
        ) else None
    )
    total_tokens = (
        max(0, int(value.total_tokens))
        if value.total_tokens is not None and (
            value.estimated or "total_tokens" in exact_fields
        ) else None
    )
    return Usage(
        input_tokens=input_tokens,
        cached_input_tokens=max(0, int(cached)) if cached is not None else None,
        output_tokens=output_tokens,
        reasoning_tokens=max(0, int(reasoning)) if reasoning is not None else None,
        audio_input_tokens=max(0, int(audio_input)) if audio_input is not None else None,
        audio_output_tokens=max(0, int(audio_output)) if audio_output is not None else None,
        accepted_prediction_tokens=max(0, int(accepted)) if accepted is not None else None,
        rejected_prediction_tokens=max(0, int(rejected)) if rejected is not None else None,
        total_tokens=total_tokens,
        measurement=(Measurement.model_validate(measurement_data)
                     if isinstance(measurement_data, dict) else Measurement(
            mode=mode,
            exact=not value.estimated,
            exact_fields=exact_fields,
            estimated_fields=(["input_tokens", "output_tokens", "total_tokens"] if value.estimated else []),
        )),
        provider_raw=extras,
    )


def _chat_usage_from_raw(raw: dict[str, Any]) -> ChatUsage:
    """Normalize one Chat Completions usage object before protocol bridging."""

    prompt_tokens = max(0, int(raw.get("prompt_tokens") or 0))
    completion_tokens = max(0, int(raw.get("completion_tokens") or 0))
    total_value = raw.get("total_tokens")
    total_tokens = max(
        0,
        int(
            total_value
            if total_value is not None
            else prompt_tokens + completion_tokens
        ),
    )
    known = {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "estimated",
        "source",
        "reported_fields",
    }
    reported_fields = raw.get("reported_fields")
    if not isinstance(reported_fields, list):
        reported_fields = []
        if raw.get("prompt_tokens") is not None or raw.get("input_tokens") is not None:
            reported_fields.append("input_tokens")
        if raw.get("completion_tokens") is not None or raw.get("output_tokens") is not None:
            reported_fields.append("output_tokens")
        if total_value is not None:
            reported_fields.append("total_tokens")
    return ChatUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        estimated=bool(raw.get("estimated", False)),
        source=str(raw.get("source") or "provider"),
        extra={
            **{key: value for key, value in raw.items() if key not in known},
            "reported_fields": reported_fields,
        },
    )


def _chat_usage(value: Usage) -> ChatUsage:
    return ChatUsage(
        prompt_tokens=int(value.input_tokens or 0),
        completion_tokens=int(value.output_tokens or 0),
        total_tokens=int(value.total_tokens or 0),
        estimated=not value.measurement.exact,
        source=str(value.measurement.mode),
        extra={
            "cached_tokens": value.cached_input_tokens,
            "reasoning_tokens": value.reasoning_tokens,
            "audio_input_tokens": value.audio_input_tokens,
            "audio_output_tokens": value.audio_output_tokens,
            "accepted_prediction_tokens": value.accepted_prediction_tokens,
            "rejected_prediction_tokens": value.rejected_prediction_tokens,
            "stages": [item.model_dump(mode="json", exclude_none=True) for item in value.stages],
            "measurement": value.measurement.model_dump(mode="json"),
        },
    )


def _protocol_annotations(values: Any) -> list[Annotation]:
    """Normalize provider annotation shapes to the closed Kemo 2.0 model."""

    if not values:
        return []
    result: list[Annotation] = []
    for raw in values if isinstance(values, list) else []:
        if not isinstance(raw, dict):
            raise CapabilityError("Chat provider annotations 必须是对象数组")
        kind = str(raw.get("type") or "")
        nested = (checked_300 if isinstance(checked_300 := raw.get(kind), dict) else raw)
        payload: dict[str, Any] = {
            "type": kind,
            "content_index": int(raw.get("content_index", 0)),
            "title": nested.get("title"),
            "start_index": nested.get("start_index"),
            "end_index": nested.get("end_index"),
        }
        if kind == "url_citation":
            payload["url"] = nested.get("url")
        elif kind == "file_citation":
            payload["file_id"] = nested.get("file_id") or nested.get("file_citation")
        else:
            raise CapabilityError(f"Chat provider 返回未支持的 annotation 类型：{kind or 'unknown'}")
        try:
            result.append(Annotation.model_validate(payload))
        except Exception as exc:
            raise CapabilityError("Chat provider annotations 不符合 Kemo 2.0 约束") from exc
    return result


def _protocol_logprobs(value: Any) -> MessageLogprobs | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise CapabilityError("Chat provider logprobs 必须是对象")
    content = value.get("content")
    if content is None:
        return MessageLogprobs(content=[])
    try:
        return MessageLogprobs.model_validate({"content": content})
    except Exception as exc:
        raise CapabilityError("Chat provider logprobs 不符合 Kemo 2.0 约束") from exc
