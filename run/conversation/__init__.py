"""Conversation orchestration domain."""

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from .credentials import CredentialInputError as CredentialInputError, check_conversation_text as check_conversation_text
    from run.infra import EngineError as EngineError
    from run.conversation.guidance import HandoffAction as HandoffAction
    from run.conversation.provider_events import (
        is_context_length_exceeded as is_context_length_exceeded,
        response_terminal_error as response_terminal_error,
    )
    from run.conversation.provider_exchange import ProviderResponseError as ProviderResponseError
    from run.conversation.runtime import (
        handle_request as handle_request, compress_context as compress_context,
        iter_request_events as iter_request_events, stream_request as stream_request,
    )

from importlib import import_module
from typing import Any

__all__ = ["EngineError", "handle_request"]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from run.conversation.engine import EngineError, handle_request

        return {"EngineError": EngineError, "handle_request": handle_request}[name]
    if name in {"TodoError", "session_todo"}:
        return getattr(import_module(".todo", __name__), name)
    for module_name in (
        "credentials",
        "request_input",
        "guidance",
        "guidance_runtime",
        "usage",
        "session_runtime",
        "provider_events",
        "provider_exchange",
        "runtime",
    ):
        module = import_module(f"run.conversation.{module_name}")
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(name)
