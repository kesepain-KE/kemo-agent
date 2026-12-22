"""Validated HTTP contracts; extra response fields remain forward-compatible."""
from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field
from run.scheduler import CRON_RETRY_LIMITS, MAX_CRON_TIMEOUT_SECONDS


class ResponseObject(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True, allow_inf_nan=False)


class TaskSummaryResponse(ResponseObject):
    active_plans: int
    waiting_plans: int
    enabled_crons: int
    completed_plans: int


class ProgressResponse(ResponseObject):
    completed: int
    total: int
    percent: float


class StepResponse(ResponseObject):
    step_id: str
    title: str
    status: str
    depends_on: list[str]


class PlanResponse(ResponseObject):
    plan_id: str
    title: str
    status: str
    revision: int
    source: str
    session_id: str
    steps: list[StepResponse]
    progress: ProgressResponse


class TasksResponse(ResponseObject):
    user: str
    summary: TaskSummaryResponse
    plans: list[PlanResponse]
    cron_tasks: list[dict[str, Any]]
    executions: list[dict[str, Any]]


class ApiStatusResponse(ResponseObject):
    type: str
    model: str
    configured: bool


class ContextResponse(ResponseObject):
    percent: float
    used_tokens: int
    max_tokens: int


class HourlyTokens(ResponseObject):
    sent_tokens: int
    received_tokens: int
    cached_tokens: int
    request_count: int


class TokenResponse(ResponseObject):
    date: str
    timezone: str
    sent_tokens: int
    received_tokens: int
    total_tokens: int
    cached_tokens: int
    cache_rate: float
    request_count: int
    estimated: bool
    trend: list[int]
    hourly: list[HourlyTokens] = Field(default_factory=list)


class TokenEntry(HourlyTokens):
    id: str
    total_tokens: int
    last_seen: str
    tool_count: int
    cache_rate: float
    cache_base: int
    estimated_count: int
    unknown_count: int
    reasoning_tokens: int


class TokenReport(ResponseObject):
    tokens: TokenResponse
    dimension: str
    period: str
    page: int
    page_size: int
    more: bool
    retention_days: int
    rows: list[TokenEntry]


class PromptComponentResponse(ResponseObject):
    id: str
    name: str
    state: str
    chars: int
    tokens: int
    source_files: list[str]
    injected_items: int
    original_items: int


class PromptResponse(ResponseObject):
    content: str
    total_chars: int
    estimated_tokens: int
    components: list[PromptComponentResponse]


class RouteSummaryResponse(ResponseObject):
    connected_transports: int
    total_transports: int


class MessageRoutesResponse(ResponseObject):
    summary: RouteSummaryResponse
    routes: list[dict[str, Any]]


class SystemCronResponse(ResponseObject):
    tracking: str
    tasks: list[dict[str, Any]]
    executions: list[dict[str, Any]]


class ProviderCongestionResponse(ResponseObject):
    active_requests: int
    max_requests: int
    available_requests: int
    waiting_estimate: int


class WebCongestionResponse(ResponseObject):
    active_chats: int
    max_chats: int
    pending_chats: int
    max_pending: int


class RouterCongestionResponse(ResponseObject):
    active_workers: int
    max_workers: int
    queued_messages: int
    max_queued: int


class CongestionResponse(ResponseObject):
    provider: ProviderCongestionResponse
    web: WebCongestionResponse
    message_router: RouterCongestionResponse


class DatabaseSizeResponse(ResponseObject):
    key: Literal["history", "memory", "agents", "plans", "usage", "logs"]
    state: Literal["available", "missing", "unavailable"]
    main_bytes: int | None
    wal_bytes: int | None


class StorageResponse(ResponseObject):
    databases: list[DatabaseSizeResponse]
    total_bytes: int | None
    disk_free_bytes: int | None
    rss_bytes: int | None
    read_bytes: int | None
    write_bytes: int | None
    process_started_at: float | None


class RuntimeResponse(ResponseObject):
    user: str
    api: ApiStatusResponse
    context: ContextResponse
    tokens: TokenResponse
    prompt: PromptResponse
    message_routes: MessageRoutesResponse
    system_cron: SystemCronResponse
    congestion: CongestionResponse
    storage: StorageResponse | None = None


class KnowledgeSummaryResponse(ResponseObject):
    documents: int
    user_documents: int
    shared_documents: int
    global_documents: int


class KnowledgeDocumentResponse(ResponseObject):
    scope: str
    relative_path: str
    title: str
    size: int
    updated_at: float
    active_for_main_agent: bool


class KnowledgeRootResponse(ResponseObject):
    scope: str
    relative_path: str
    absolute_path: str
    active_for_main_agent: bool


class KnowledgeDirectoryResponse(ResponseObject):
    scope: str
    relative_path: str
    name: str
    updated_at: float


class KnowledgeResponse(ResponseObject):
    user: str
    summary: KnowledgeSummaryResponse
    documents: list[KnowledgeDocumentResponse]
    roots: list[KnowledgeRootResponse]
    directories: list[KnowledgeDirectoryResponse]


class MemoryResponse(ResponseObject):
    user: str
    summary: dict[str, int]
    items: list[dict[str, Any]]


class ArchiveTagResponse(BaseModel):
    id: int
    name: str


class HistoryTagSummaryResponse(ArchiveTagResponse):
    archive_count: int


class HistoryTagsResponse(BaseModel):
    user: str
    tags: list[HistoryTagSummaryResponse]
    total: int
    offset: int
    next_offset: int | None
    has_more: bool


class HistoryTagResponse(BaseModel):
    user: str
    tag: HistoryTagSummaryResponse


class DeleteHistoryTagResponse(BaseModel):
    user: str
    tag_id: int
    deleted: bool
    removed_links: int


class SessionTagsResponse(BaseModel):
    user: str
    source: str
    session_id: str
    generation: str
    tags: list[ArchiveTagResponse]


class HistoryTagAssignmentResponse(SessionTagsResponse):
    selected: bool


class MemorySourceCardResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    card_id: str
    seq: int
    role: Literal["user", "assistant"]
    raw_kind: Literal["user_text", "agent_text"]
    raw_level: Literal["initial", "guidance", "interim", "final"]
    evidence_date: str


class MemorySourceArchiveResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    archive_id: str
    source: str
    session_id: str
    archive_date: str
    card_attribution_unresolved: bool
    cards: list[MemorySourceCardResponse]
    next_card_offset: int | None


class MemorySourcesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    memory_ref: str
    tier: Literal["seven_days", "one_month", "half_year", "permanent"]
    filename: str
    status: Literal["available", "no_registration", "sources_unavailable"]
    has_sources: bool
    total_archives: int
    archives: list[MemorySourceArchiveResponse]
    next_offset: int | None


class WriteBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PlanBody(WriteBody):
    # Legacy clients may send scope, but only URL/query identity is authoritative.
    user: str | None = None
    source: str | None = None
    session_id: str | None = None
    plan_id: str | None = None
    title: str | None = None
    description: str | None = None
    steps: list[dict[str, Any]] | None = None
    status: str | None = None
    auto_accept: bool | None = None
    reminder: str | None = None
    current_step: str | None = None
    revision: int | None = Field(default=None, ge=1)


class PlanEditBody(WriteBody):
    title: str | None = None
    description: str | None = None
    steps: list[dict[str, Any]] | None = None
    revision: int | None = Field(default=None, ge=1)


class RetryBody(WriteBody):
    revision: int | None = Field(default=None, ge=1)


class RollbackBody(WriteBody):
    revision: int = Field(ge=1)
    current_revision: int = Field(ge=1)


class CleanupItem(WriteBody):
    id: str
    version: str


class CleanupBody(WriteBody):
    category: Literal["plans", "crons", "executions"]
    source: str = "web"
    session_id: str = ""
    items: list[CleanupItem] = Field(max_length=10000)


class CronBody(WriteBody):
    title: str | None = None
    prompt: str | None = None
    type: Literal["once", "daily", "weekly", "monthly", "recurring"] | None = None
    status: str | None = None
    interval_seconds: int | None = Field(default=None, ge=1)
    time: str | None = None
    times: list[str] | None = None
    weekdays: list[int] | None = None
    month_days: list[int] | None = None
    start_date: str | None = None
    end_date: str | None = None
    next_run_at: str | None = None
    max_runs: int | None = Field(default=None, ge=1)
    timeout: int | None = Field(default=None, ge=1, le=MAX_CRON_TIMEOUT_SECONDS)
    no_timeout: bool = False
    clear_timeout: bool = False
    retry_max_retries: int | None = Field(default=None, ge=0, le=CRON_RETRY_LIMITS["retry_max_retries"][1])
    retry_initial_seconds: int | None = Field(default=None, ge=1, le=CRON_RETRY_LIMITS["retry_initial_seconds"][1])
    retry_max_seconds: int | None = Field(default=None, ge=1, le=CRON_RETRY_LIMITS["retry_max_seconds"][1])
    retry_on_timeout: bool | None = None
