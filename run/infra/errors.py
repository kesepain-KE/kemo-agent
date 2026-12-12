"""Public runtime errors shared by the conversation execution modules."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from run.retry.policy import FailureView


class EngineError(RuntimeError):
    """The run core rejected or failed a conversation request."""

    def __init__(
        self, message: str, *, status: str = "failed", terminal_event: str = "exception",
        failure: FailureView | None = None, execution_unconfirmed: bool = False,
        failed_request_id: str = "", partial_response: bool = False,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.terminal_event = terminal_event
        self.failure = failure
        self.execution_unconfirmed = execution_unconfirmed
        self.failed_request_id = failed_request_id
        self.partial_response = partial_response


class ContextLengthExceededError(EngineError):
    """The Provider rejected the request because its context is too large."""
