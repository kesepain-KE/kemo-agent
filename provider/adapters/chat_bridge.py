"""Formal Kemo Provider adapter backed by OpenAI Chat Completions."""

from __future__ import annotations

from typing import Literal
import hmac
import json
from secrets import token_bytes

from collections.abc import Iterable
from typing import Any
import copy

from provider.adapters.compat import (
    chat_response_to_kemo,
    kemo_request_to_chat,
    chat_stream_to_protocol,
)
from provider.adapters.image_content import validate_chat_request
from provider.adapters.context_fidelity import FEATURE, NativeProjection, invalid, native_projection, to_native_wire
from provider.chat_profiles import resolve_chat_profile
from provider.openai_chat import (
    OpenAIChatTransport,
    deepseek_reasoning_effort,
    is_deepseek_chat,
)
from provider.protocol.models import (
    KemoRequest,
    KemoResponse,
    ModelCapabilities,
    ReasoningItem,
    ToolResultItem,
)
from provider.protocol.errors import CapabilityError
from provider.protocol.streaming import ProviderStreamEvent
from provider.protocol.validation import (
    validate_provider_options,
    validate_request_against_capabilities,
)
from provider.token_usage import complete_usage
from provider.request_scope import UNSCOPED, current_request_scope

_PROCESS_SCOPE_KEY = token_bytes(32)


class ChatBridgeProvider:
    """Expose the Kemo contract over a standard ``/chat/completions`` API.

    This is a selected transport mode, not a fallback for the native Kemo
    gateway. Maintained local profiles and a labelled basic compatibility
    policy make Chat usable without requiring user-written capability JSON.
    """

    mode: Literal["chat"] = "chat"

    def __init__(self, config: dict[str, Any]) -> None:
        self._config = copy.deepcopy(config)
        selected = resolve_chat_profile(self._config, str(config["model"]))
        self._capability_profile = selected.profile
        effective_config = {**self._config, "capabilities": selected.profile}
        self._transport = OpenAIChatTransport(effective_config)
        self._is_deepseek = is_deepseek_chat(effective_config)
        self._continuation_models: set[str] = set()
        self._native_key = token_bytes(32)

    def _model_context(self, model: str) -> tuple[dict[str, Any], OpenAIChatTransport, bool]:
        if model == self._transport.model:
            return self._capability_profile, self._transport, self._is_deepseek
        selected = resolve_chat_profile(self._config, model)
        config = {**self._config, "model": model, "capabilities": selected.profile}
        return selected.profile, OpenAIChatTransport(config), is_deepseek_chat(config)

    def validate(self, request: KemoRequest) -> None:
        profile, transport, deepseek = self._model_context(request.model)
        # Actual adapter-issued continuation state is evidence of support.
        # User capability declarations cannot grant this advanced feature.
        policy = transport._chat_compat
        if policy is not None and any(
            isinstance(item, ReasoningItem) and item.provider_state is not None
            and policy._decode_state(item.provider_state.model_dump(mode="json"), request.model)
            for item in request.input
        ):
            self._continuation_models.add(request.model)
        validate_chat_request(request)
        # Empty options are valid without a profile; non-empty options require
        # an explicit allow-list and are never forwarded based on a vendor
        # prefix alone.
        validate_provider_options(request.provider_options, profile)
        for index, item in enumerate(request.input):
            if isinstance(item, ToolResultItem) and any(
                block.type not in {"text", "json", "reference"} for block in item.content
            ):
                raise CapabilityError("Chat 工具结果不支持原生媒体；请通过媒体输入队列传入",
                                      path=f"input[{index}].content")
        # This bridge exposes one response, never a batch. Validate the
        # effective single-candidate request while retaining the caller DTO.
        capability_request = request.model_copy(update={
            "generation": request.generation.model_copy(update={"n": 1}),
        })
        if deepseek:
            request_updates: dict[str, Any] = {}
            if request.reasoning is not None and request.reasoning.enabled:
                request_updates["reasoning"] = request.reasoning.model_copy(
                    update={
                        "effort": deepseek_reasoning_effort(
                            request.reasoning.effort
                        )
                    }
                )
            # Thinking-mode DeepSeek ignores these generation controls;
            # validate the effective adapter request rather than rejecting
            # an option that this branch will intentionally clean up.
            thinking_enabled = request.reasoning is not None and request.reasoning.enabled
            if thinking_enabled and (
                request.generation.presence_penalty is not None
                or request.generation.frequency_penalty is not None
            ):
                request_updates["generation"] = capability_request.generation.model_copy(
                    update={
                        "presence_penalty": None,
                        "frequency_penalty": None,
                    }
                )
            if request_updates:
                capability_request = capability_request.model_copy(update=request_updates)
        validate_request_against_capabilities(
            capability_request,
            self.capabilities(request.model),
        )

    def capabilities(self, model: str) -> ModelCapabilities:
        capabilities = resolve_chat_profile(self._config, model).capabilities
        if model in self._continuation_models:
            return capabilities.model_copy(update={
                "provider_id": "chat-adapter",
                "reasoning": capabilities.reasoning.model_copy(update={"persisted_state": True}),
            })
        return capabilities

    def _preview_native(
        self, request: KemoRequest, profile: dict[str, Any], transport: OpenAIChatTransport, deepseek: bool,
    ) -> tuple[str | None, NativeProjection]:
        if FEATURE not in request.extensions:
            return None, NativeProjection({})
        if (self._config.get(FEATURE) is not True or not deepseek
                or request.reasoning is None or not request.reasoning.enabled):
            raise invalid("native_replay_unavailable")
        identity = current_request_scope()
        # In the absence of a trusted local identity, don't let separate SDK
        # bridge instances share replay authority. A scoped credential-less
        # test route is never assumed to survive a process restart.
        if identity == UNSCOPED:
            key = self._native_key
        elif transport.api_key:
            key = hmac.digest(transport.api_key.encode("utf-8"), b"kemo-native-chat-scope-key/v1", "sha256")
        else:
            key = _PROCESS_SCOPE_KEY
        binding = json.dumps(
            ["kemo-native-chat-scope/v1", identity, transport.base_url, request.model, profile,
             deepseek_reasoning_effort(request.reasoning.effort)],
            ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
        scope = hmac.digest(key, binding, "sha256").hex()
        return scope, native_projection(request, request.extensions[FEATURE], scope=scope)

    def create(self, request: KemoRequest) -> KemoResponse:
        self.validate(request)
        profile, transport, deepseek = self._model_context(request.model)
        scope, originals = self._preview_native(request, profile, transport, deepseek)
        payload = request.model_copy(update={
            "stream": False, "generation": request.generation.model_copy(update={"n": 1}),
        })
        chat_request = kemo_request_to_chat(
            payload,
            provider_profile=profile,
            deepseek=deepseek,
            native_empty_anchors=originals.empty_anchors,
        )
        if scope is not None:
            chat_request = to_native_wire(chat_request, originals.call_ids)
        return complete_usage(request, chat_response_to_kemo(
            transport.chat(chat_request), request, native_scope=scope
        ))

    def stream(self, request: KemoRequest) -> Iterable[ProviderStreamEvent]:
        self.validate(request)
        profile, transport, deepseek = self._model_context(request.model)
        scope, originals = self._preview_native(request, profile, transport, deepseek)
        payload = request.model_copy(update={
            "stream": True, "generation": request.generation.model_copy(update={"n": 1}),
        })
        chat_request = kemo_request_to_chat(
            payload,
            provider_profile=profile,
            deepseek=deepseek,
            native_empty_anchors=originals.empty_anchors,
        )
        if scope is not None:
            chat_request = to_native_wire(chat_request, originals.call_ids)
        return chat_stream_to_protocol(
            transport.chat_stream(chat_request),
            payload,
            capabilities=self.capabilities(request.model),
            native_scope=scope,
        )
