"""Web 业务层对 HTTP 适配器公开的稳定异常合同。"""

from __future__ import annotations


class WebServiceError(RuntimeError):
    code = "internal_error"
    status = 500
    headers: dict[str, str] | None = None


class InvalidRequestError(WebServiceError):
    code = "invalid_request"
    status = 400


class ProviderDiscoveryError(WebServiceError):
    code = "provider_discovery_failed"
    status = 502


class ProviderAccessError(WebServiceError):
    code = "provider_access_denied"

    def __init__(self, message: str, *, status: int) -> None:
        super().__init__(message)
        self.status = status if status in {401, 403} else 403


class ProviderModelUnavailableError(WebServiceError):
    code = "provider_model_unavailable"
    status = 404


class ProviderCapabilityError(WebServiceError):
    code = "provider_capability_failed"
    status = 502


class NotFoundError(WebServiceError):
    code = "not_found"
    status = 404


class HistoryTagNotFoundError(NotFoundError):
    code = "history_tag_not_found"


class SessionClosedError(NotFoundError):
    code = "session_closed"


class ConflictError(WebServiceError):
    code = "conflict"
    status = 409


class PlanRevisionConflictError(ConflictError):
    code = "plan_revision_conflict"


class TooManyChatsError(WebServiceError):
    code = "too_many_chats"
    status = 503

    def __init__(self, message: str, *, retry_after: float) -> None:
        super().__init__(message)
        self.headers = {"Retry-After": str(max(1, int(retry_after)))}
