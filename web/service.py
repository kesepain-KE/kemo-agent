"""基于现有运行、历史记录和用户 API 的面向 Web 的服务适配器。"""

from __future__ import annotations

import math
import logging
import copy
from collections import OrderedDict
from uuid import uuid4
import re
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterator

from pydantic import ValidationError

from events import RunEvent
from provider.protocol.models import (
    AudioContent,
    FileContent,
    ImageContent,
    VideoContent,
)
from run.agents import AgentRunner
from run.cards import CardConflictError
from run.extensions import history_attachment_descriptors
from run.config import (
    ConfigError,
    cron_session_idle_close_seconds,
    load_config,
)
from run.engine import compress_context, iter_request_events
from run.history import (
    queue_memory_extraction,
    touch_session_lease,
    cleanup_empty_web_sessions as cleanup_empty_history_sessions,
    inspect_stale_web_sessions,
    active_session_lease_clients,
    release_durable_session_lease,
    WEB_STARTUP_INSPECTION_DELAY_SECONDS,
)
from run.history import (
    close_session as close_index_session,
    reopen_session as reopen_index_session,
    queue_summary as queue_history_summary,
    find_record as find_index_record,
)
from run.tasks import (
    PlanError,
    PlanNotFoundError,
    PlanStore,
    new_owner,
    next_plan_step,
    reset_step,
)
from run.memory import extract_card_memory
from run.config import list_users
from web.constants import (
    AUDIO_PREVIEW_MAX_BYTES,
    AVATAR_MAX_BYTES,
    COMPLETION_SOUND_MAX_BYTES,
    FAILURE_SOUND_MAX_BYTES,
    FILE_UPLOAD_MAX_BYTES,
    IMAGE_PREVIEW_MAX_BYTES,
    IMPORTANT_MEMORY_MAX_HARD_CHARS,
    SESSION_LEASE_TTL_SECONDS,
    SKILL_ARCHIVE_MAX_BYTES,
    TEXT_DOCUMENT_MAX_CHARS,
    VIDEO_PREVIEW_MAX_BYTES,
    _CLIENT_ID_RE,
    _CONTENT_LIST_ADAPTER,
    _RUN_ID_RE,
    _SESSION_RE,
    _SESSION_TITLE_RE,
)
from web.errors import (
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    ProviderDiscoveryError,
    TooManyChatsError,
    WebServiceError,
)
from web.services.artifact_resolver import DownloadArtifactResolver
from web.services.chat_stream import ActiveRun, stream_chat as _stream_chat
from web.services.chat_gate import _UserChatGate
from web.services.event_stream import QueueEventStream
from web.services.files import FileServiceMixin
from web.services.backgrounds import BackgroundServiceMixin
from web.services.identity import IdentityServiceMixin
from web.services.knowledge import KnowledgeServiceMixin
from web.services.memory import MemoryServiceMixin
from web.services.modules import MessageExpandServiceMixin
from web.services.runtime import RuntimeServiceMixin, _usage_cache_tokens
from web.services.run_control import RunControlServiceMixin
from web.services.sense import SenseServiceMixin
from web.services.sessions import SessionServiceMixin
from web.services.settings import SettingsServiceMixin, _fetch_remote_version_manifest
from web.services.skills import SkillServiceMixin
from web.services.tasks import TaskServiceMixin
from web.services.decisions import DecisionServiceMixin


__all__ = [
    "AUDIO_PREVIEW_MAX_BYTES",
    "AVATAR_MAX_BYTES",
    "COMPLETION_SOUND_MAX_BYTES",
    "FAILURE_SOUND_MAX_BYTES",
    "ActiveRun",
    "ConflictError",
    "FILE_UPLOAD_MAX_BYTES",
    "IMAGE_PREVIEW_MAX_BYTES",
    "IMPORTANT_MEMORY_MAX_HARD_CHARS",
    "InvalidRequestError",
    "NotFoundError",
    "ProviderDiscoveryError",
    "SKILL_ARCHIVE_MAX_BYTES",
    "TEXT_DOCUMENT_MAX_CHARS",
    "TooManyChatsError",
    "VIDEO_PREVIEW_MAX_BYTES",
    "WebRunService",
    "WebServiceError",
    "_usage_cache_tokens",
]


class WebRunService(
    DecisionServiceMixin,
    BackgroundServiceMixin,
    RunControlServiceMixin,
    FileServiceMixin,
    IdentityServiceMixin,
    KnowledgeServiceMixin,
    MemoryServiceMixin,
    MessageExpandServiceMixin,
    RuntimeServiceMixin,
    SenseServiceMixin,
    SessionServiceMixin,
    SettingsServiceMixin,
    SkillServiceMixin,
    TaskServiceMixin,
):
    """A thin, injectable boundary between HTTP routes and the Run core."""

    def __init__(
        self,
        root: Path,
        *,
        event_source: Callable[..., Iterator[RunEvent]] = iter_request_events,
        context_compressor: Callable[..., dict[str, Any]] = compress_context,
        runtime_status_provider: Callable[[], dict[str, Any]] | None = None,
        message_health_checker: Callable[[str, str], dict[str, Any]] | None = None,
        message_transport_remover: Callable[[str, str], None] | None = None,
        plan_waker: Callable[[], None] | None = None,
        summary_waker: Callable[[], None] | None = None,
        memory_waker: Callable[[], None] | None = None,
        router_ref: Any | None = None,
        version_manifest_fetcher: Callable[[str, float], dict[str, Any]] = _fetch_remote_version_manifest,
    ) -> None:
        self.root = root.resolve()
        from store.runtime.service import Market
        self.market = Market(self.root)
        self.event_source = event_source
        self.context_compressor = context_compressor
        self.runtime_status_provider = runtime_status_provider
        self.message_health_checker = message_health_checker
        self.message_transport_remover = message_transport_remover
        self.plan_waker = plan_waker
        self.summary_waker = summary_waker
        self.memory_waker = memory_waker
        self.startup_inspection_delay_seconds = WEB_STARTUP_INSPECTION_DELAY_SECONDS
        self._startup_inspection_lock = threading.Lock()
        self._startup_inspection_result: dict[str, Any] = {'state': 'pending', 'users': {}}
        self._router_ref = router_ref
        self.version_manifest_fetcher = version_manifest_fetcher
        self._active_runs: dict[str, ActiveRun] = {}
        self._finished_runs: OrderedDict[str, ActiveRun] = OrderedDict()
        self._active_runs_lock = threading.RLock()
        self._session_leases: dict[tuple[str, str, str], dict[str, float]] = {}
        self._chat_gates: dict[str, _UserChatGate] = {}
        self._chat_gates_lock = threading.Lock()
        self._file_upload_lock = threading.RLock()
        self._download_artifact_resolver = DownloadArtifactResolver()
        self._skill_upload_lock = threading.RLock()
        self._version_check_lock = threading.Lock()
        self._version_check_cache: tuple[float, dict[str, Any]] | None = None
        from run.infra import BoundedReadCache
        self._overview_cache = BoundedReadCache(max_entries=32, max_bytes=8 * 1024 * 1024, per_owner=4)
        self._kemo_catalog_lock = threading.RLock()
        self._kemo_catalog_cache: dict[
            tuple[str, str, str], tuple[float, Any]
        ] = {}

    def _get_chat_gate(self, user: str) -> _UserChatGate:
        try:
            config = load_config(user, self.root)
        except ConfigError:
            # WebRunService 也用于最小化嵌入/测试环境；缺少完整配置时
            # 维持既有行为并使用安全默认值，不能让并发层反向破坏启动。
            config = {}
        web_config = config.get("web") or {}
        if not isinstance(web_config, dict):
            web_config = {}
        try:
            max_concurrent = int(web_config.get("max_concurrent_chats", 3))
        except (TypeError, ValueError):
            max_concurrent = 3
        try:
            max_pending = int(web_config.get("max_pending_chats", 5))
        except (TypeError, ValueError):
            max_pending = 5
        try:
            pending_timeout = float(web_config.get("pending_chat_timeout", 30.0))
        except (TypeError, ValueError):
            pending_timeout = 30.0
        if not math.isfinite(pending_timeout):
            pending_timeout = 30.0
        max_concurrent = max(1, max_concurrent)
        max_pending = max(0, max_pending)
        pending_timeout = max(1.0, pending_timeout)

        with self._chat_gates_lock:
            gate = self._chat_gates.get(user)
            if gate is not None:
                if gate.matches(max_concurrent, max_pending, pending_timeout):
                    return gate
                status = gate.status()
                if status["active_chats"] or status["pending_chats"]:
                    # 在途请求继续服从创建时的闸门，等完全空闲后再原子替换。
                    return gate
            gate = _UserChatGate(
                max_concurrent=max_concurrent,
                max_pending=max_pending,
                pending_timeout=pending_timeout,
            )
            self._chat_gates[user] = gate
            return gate

    def chat_gate_status(self) -> dict[str, dict[str, int]]:
        with self._chat_gates_lock:
            return {user: gate.status() for user, gate in self._chat_gates.items()}

    def health(self) -> dict[str, Any]:
        return {"status": "ok", "service": "kemo-agent-web", "version": 2}

    def users(self) -> list[dict[str, str]]:
        return [{"name": user} for user in list_users(self.root)]

    def require_user(self, user: Any) -> str:
        if not isinstance(user, str) or not user.strip():
            raise InvalidRequestError("user 必须是非空字符串")
        name = user.strip()
        if name not in set(list_users(self.root)):
            raise NotFoundError(f"用户不存在：{name}")
        return name

    def require_source(self, source: Any = "web") -> str:
        if source not in {"web", "app"}:
            raise InvalidRequestError("交互 API 当前仅允许 source=web 或 source=app")
        return str(source)

    def require_history_source(
        self,
        source: Any = "web",
        *,
        allow_all: bool = False,
    ) -> str | None:
        """Validate a read-only history source without granting mutation rights."""

        if not isinstance(source, str):
            raise InvalidRequestError("source 必须是字符串")
        value = source.strip()
        if allow_all and value in {"", "all"}:
            return None
        if value in {"web", "app", "cli", "interactive", "direct_api", "telegram", "onebot"}:
            return value
        if value.startswith("message:"):
            platform = value.split(":", 1)[1]
            if platform and len(platform) <= 64 and all(
                character.isalnum() or character in {"-", "_", "."}
                for character in platform
            ):
                return value
        if re.fullmatch(r"background:cron:cron_[0-9a-f]{8}", value):
            return value
        raise InvalidRequestError("source 不是受支持的历史来源")

    def require_session_id(self, session_id: Any) -> str:
        if not isinstance(session_id, str):
            raise InvalidRequestError("session_id 必须是字符串")
        value = session_id.strip()
        if not _SESSION_RE.fullmatch(value):
            raise InvalidRequestError("session_id 必须是 1–128 字符且不能包含控制字符")
        return value

    def require_client_id(self, client_id: Any, *, optional: bool = True) -> str:
        if client_id in (None, "") and optional:
            return ""
        if not isinstance(client_id, str) or not _CLIENT_ID_RE.fullmatch(client_id.strip()):
            raise InvalidRequestError("client_id 必须是 8–128 位字母、数字、下划线或连字符")
        return client_id.strip()

    def _prune_session_leases_locked(self, now: float | None = None) -> None:
        cutoff = (time.monotonic() if now is None else now) - SESSION_LEASE_TTL_SECONDS
        for key, clients in list(self._session_leases.items()):
            active = {client: seen for client, seen in clients.items() if seen >= cutoff}
            if active:
                self._session_leases[key] = active
            else:
                self._session_leases.pop(key, None)

    def _touch_session_lease_locked(
        self,
        user: str,
        source: str,
        session_id: str,
        client_id: str,
        *, require_existing: bool = False,
    ) -> int:
        if not client_id:
            return 0
        if source in {'web', 'app'}:
            exists = touch_session_lease(self.root, user, source, session_id, client_id)
            if not exists:
                return 0
        self._prune_session_leases_locked()
        clients = self._session_leases.setdefault((user, source, session_id), {})
        clients[client_id] = time.monotonic()
        return len(clients)

    def _session_idle_close_seconds(self, user: str) -> int:
        try:
            return cron_session_idle_close_seconds(load_config(user, self.root))
        except (ConfigError, OSError, ValueError, TypeError):
            return 90 * 60

    def _release_session_lease_locked(
        self,
        user: str,
        source: str,
        session_id: str,
        client_id: str,
    ) -> int:
        self._prune_session_leases_locked()
        key = (user, source, session_id)
        clients = self._session_leases.get(key, {})
        if client_id:
            clients.pop(client_id, None)
        if clients:
            self._session_leases[key] = clients
            return len(clients)
        self._session_leases.pop(key, None)
        # Memory only: legacy presence expires naturally. Sequenced page
        # transitions are persisted separately by services.presence.
        return 0

    def _other_durable_session_clients_locked(
        self, user: str, source: str, session_id: str, client_id: str,
    ) -> list[str]:
        if source not in {'web', 'app'}:
            return []
        return active_session_lease_clients(
            self.root, user, source, session_id,
            exclude_client_id=client_id,
        )

    def _release_durable_session_lease_locked(
        self, user: str, source: str, session_id: str, client_id: str,
    ) -> None:
        if source in {'web', 'app'} and client_id:
            release_durable_session_lease(
                self.root, user, source, session_id, client_id,
            )

    def reopen_session(
        self,
        user: Any,
        session_id: Any,
        client_id: Any = "",
        *,
        source: Any = "web",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        normalized_source = self.require_source(source)
        normalized_session = self.require_session_id(session_id)
        normalized_client = self.require_client_id(client_id)
        with self._active_runs_lock:
            if any(
                active.user == name
                and active.source == normalized_source
                and active.session_id == normalized_session
                for active in self._active_runs.values()
            ):
                raise ConflictError("会话正在运行，结束当前响应后再重开")
            try:
                record = reopen_index_session(
                    self.root,
                    name,
                    normalized_source,
                    normalized_session,
                )
            except CardConflictError as exc:
                raise ConflictError(str(exc)) from exc
            if record is None:
                raise NotFoundError(
                    f"会话不存在、已经删除或无法重开：{normalized_session}"
                )
            active_clients = self._touch_session_lease_locked(
                name,
                normalized_source,
                normalized_session,
                normalized_client,
            )
        return {
            "user": name,
            "source": normalized_source,
            "session_id": normalized_session,
            "client_id": normalized_client,
            "reopened": True,
            "active_clients": active_clients,
            "session": self._index_session_payload(record),
        }

    def cleanup_empty_web_sessions(self, stop: threading.Event | None = None) -> int:
        """Low-frequency bounded sweep, also when every browser is closed."""
        from run.infra import record_runtime_event

        deleted = 0
        for user in list_users(self.root):
            if stop is not None and stop.is_set():
                break
            try:
                self.require_user(user)
                with self._active_runs_lock:
                    self._prune_session_leases_locked()
                    protected = {sid for (name, source, sid) in self._session_leases if name == user and source == 'web'}
                    protected.update(run.session_id for run in self._active_runs.values() if run.user == user and run.source == 'web')
                    result = cleanup_empty_history_sessions(self.root, user, protected_sessions=protected, limit=100)
                deleted += len(result['deleted_sessions'])
                if result['deleted_sessions']:
                    self._overview_cache.invalidate(lambda key: isinstance(key, tuple) and bool(key) and key[0] == user)
            except Exception as exc:
                record_runtime_event(self.root, user, category='backend', name='empty_web_cleanup', status='failed', error_type=type(exc).__name__)
        return deleted

    def inspect_conversation_spaces_on_startup(
        self, stop: threading.Event | None = None, *,
        queue_reason: str = 'startup_offline_session',
        event_name: str = 'startup_session_inspection',
    ) -> dict[str, Any]:
        """Run one bounded-page startup audit without executing an agent here."""
        from run.infra import record_runtime_event

        outcome: dict[str, Any] = {'state': 'running', 'users': {}, 'queued_memory': 0,
                                   'queued_summary': 0,
                                   'deleted_sessions': 0, 'errors': 0}
        with self._startup_inspection_lock:
            self._startup_inspection_result = copy.deepcopy(outcome)
        for user in list_users(self.root):
            if stop is not None and stop.is_set():
                outcome['state'] = 'stopped'
                break
            try:
                self.require_user(user)
                with self._active_runs_lock:
                    self._prune_session_leases_locked()
                    protected = {
                        session_id
                        for (owner, source, session_id), clients in self._session_leases.items()
                        if owner == user and source == 'web' and clients
                    }
                    protected.update(
                        active.session_id for active in self._active_runs.values()
                        if active.user == user and active.source == 'web'
                    )
                result = inspect_stale_web_sessions(
                    self.root,
                    user,
                    idle_seconds=self._session_idle_close_seconds(user),
                    protected_sessions=protected,
                    stop=stop,
                    queue_memory=self._queue_memory_extraction,
                    queue_summary=queue_history_summary,
                    queue_reason=queue_reason,
                )
                from run.scheduler import sweep_idle_sessions
                app_result = sweep_idle_sessions(
                    self.root,
                    user,
                    idle_seconds=self._session_idle_close_seconds(user),
                    limit=100,
                    sources={'app'},
                    queue_reason=(
                        'startup_offline_app_session'
                        if queue_reason == 'startup_offline_session'
                        else 'offline_app_session_expired'
                    ),
                )
                result['app_sessions'] = app_result
                outcome['users'][user] = result
                outcome['queued_memory'] += (
                    int(result['queued_memory_count'])
                    + int(app_result.get('queued_memory') or 0)
                )
                outcome['queued_summary'] += int(result['queued_summary_count']) + int(app_result.get('queued_summary') or 0)
                outcome['deleted_sessions'] += int(result['deleted_count'])
                outcome['errors'] += int(result['error_count']) + len(app_result.get('errors') or [])
                if result['deleted_count'] or result['closed_count'] or app_result.get('closed'):
                    self._overview_cache.invalidate(lambda key, owner=user: isinstance(key, tuple) and bool(key) and key[0] == owner)
                record_runtime_event(
                    self.root, user, category='backend', name=event_name,
                    status='failed' if result['error_count'] else 'success',
                    error_type='SessionInspectionError' if result['error_count'] else '',
                )
            except Exception as exc:
                outcome['errors'] += 1
                outcome['users'][user] = {'error': type(exc).__name__}
                record_runtime_event(
                    self.root, user, category='backend', name=event_name,
                    status='failed', error_type=type(exc).__name__,
                )
        if outcome['state'] == 'running':
            outcome['state'] = 'completed'
        if outcome['queued_memory'] and self.memory_waker is not None:
            try:
                self.memory_waker()
            except Exception as exc:
                outcome['errors'] += 1
                outcome['wake_error'] = type(exc).__name__
        if outcome['queued_summary'] and self.summary_waker is not None:
            try:
                self.summary_waker()
            except Exception as exc:
                outcome['errors'] += 1
                outcome['summary_wake_error'] = type(exc).__name__
        with self._startup_inspection_lock:
            self._startup_inspection_result = copy.deepcopy(outcome)
        return outcome

    def require_session_title(self, title: Any) -> str:
        if not isinstance(title, str):
            raise InvalidRequestError("title 必须是字符串")
        value = title.strip()
        if not _SESSION_TITLE_RE.fullmatch(value):
            raise InvalidRequestError("title 必须是 1–80 字符且不能包含控制字符")
        return value

    def require_prompt(self, prompt: Any) -> str:
        if not isinstance(prompt, str) or not prompt.strip():
            raise InvalidRequestError("prompt 必须是非空字符串")
        return prompt.strip()

    def require_content(self, content: Any) -> list[dict[str, Any]]:
        if content in (None, []):
            return []
        if not isinstance(content, list):
            raise InvalidRequestError("content 必须是 Content Block 数组")
        try:
            blocks = _CONTENT_LIST_ADAPTER.validate_python(content)
        except ValidationError as exc:
            raise InvalidRequestError("content 包含无效的多模态内容块") from exc
        media_types = (ImageContent, AudioContent, VideoContent, FileContent)
        for block in blocks:
            if isinstance(block, media_types):
                if block.source is not None:
                    raise InvalidRequestError(
                        "Web 多模态入口只接受 asset_id，不接受 URL、Base64 或本地路径"
                    )
                if not block.asset_id:
                    raise InvalidRequestError("Web 媒体内容必须提供 asset_id")
        return [block.model_dump(mode="json", exclude_none=True) for block in blocks]

    def require_run_id(self, run_id: Any) -> str:
        if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id.strip()):
            raise InvalidRequestError("run_id 必须是 8–128 位字母、数字、下划线或连字符")
        return run_id.strip()

    def has_active_runs(self) -> bool:
        with self._active_runs_lock:
            return bool(self._active_runs)

    def _queue_memory_extraction(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Preserve the service-level injection seam used by tests and embedders."""

        return queue_memory_extraction(*args, **kwargs)

    def _new_agent_runner(self, user: str, config: dict[str, Any]) -> AgentRunner:
        return AgentRunner(self.root, user, config=config)

    def stream_chat(
        self,
        user: Any,
        session_id: Any,
        prompt: Any,
        *,
        cancel_event: threading.Event,
        run_id: Any = "",
        content: Any = None,
        uploaded_files: Any = None,
        upload_checksums: dict[str, str] | None = None,
        capability_references: Any = None,
        task_plan_id: str = "",
        task_plan_mode: str = "",
        source: Any = "web",
        client_id: Any = "",
        on_finish: Callable[[], None] | None = None,
        plan_start: Callable[[], str] | None = None,
    ) -> QueueEventStream:
        """Compatibility entry point delegated to the chat stream service."""

        return _stream_chat(
            self,
            user,
            session_id,
            prompt,
            cancel_event=cancel_event,
            run_id=run_id,
            content=content,
            uploaded_files=uploaded_files,
            upload_checksums=upload_checksums,
            capability_references=capability_references,
            task_plan_id=task_plan_id,
            task_plan_mode=task_plan_mode,
            source=source,
            client_id=client_id,
            on_finish=on_finish,
            plan_start=plan_start,
        )
    def stream_plan(
        self,
        user: Any,
        session_id: Any,
        plan_id: Any,
        *,
        cancel_event: threading.Event,
        run_id: Any = "",
        source: Any = "web",
        client_id: Any = "",
    ) -> QueueEventStream:
        name = self.require_user(user)
        normalized_session = self.require_session_id(session_id)
        normalized_source = self.require_source(source)
        normalized_plan_id = str(plan_id or "").strip()
        store = PlanStore(self.root, name)

        run_id = self.require_run_id(run_id) if run_id else f"run_{uuid4().hex}"
        owner = new_owner("agent_managed", run_id)
        owner.update(integration_id="integration_" + uuid4().hex, phase="reserved")
        token = owner["executor_id"]

        def claim(current, slot):
            if (
                str(current.get("source") or "") != normalized_source
                or str(current.get("session_id") or "") != normalized_session
            ):
                raise ConflictError(
                    f"计划 {normalized_plan_id} 不属于当前对话空间"
                )
            slot.require_idle()
            status = str(current.get("status") or "")
            if status not in {"pending", "approved", "paused"}:
                raise ConflictError(
                    f"计划 {normalized_plan_id} 当前状态为 {status!r}，无法开始执行"
                )
            slot.claim(current, owner)
            current["status"] = "running"

        try:
            store.retire_drained(normalized_plan_id, scope=(normalized_source, normalized_session))
            plan = store.update(normalized_plan_id, transition=claim)
        except PlanNotFoundError as exc:
            raise NotFoundError(str(exc)) from None
        except ConflictError:
            raise
        except (PlanError, RuntimeError, ValueError) as exc:
            raise ConflictError(str(exc)) from None

        # Preview the same legacy in-flight reset as activation, without changing
        # the persisted steps if the worker never starts.
        for step in plan["steps"]:
            if step["status"] == "running":
                reset_step(step)
        next_step = next_plan_step(plan)
        next_description = (
            f"{next_step.get('step_id')} - {next_step.get('title', '')}："
            f"{next_step.get('description', '')}"
            if next_step is not None
            else "请读取计划并确认剩余可执行步骤"
        )
        control_prompt = (
            "【任务计划连续执行】\n"
            f"计划 ID：{normalized_plan_id}\n"
            f"起始步骤：{next_description}\n\n"
            "这是用户批准后的连续执行，不是新的用户提问。完整活跃计划已注入系统提示词。\n"
            "请严格按依赖顺序逐步执行：每次只执行一个步骤；成功后立即调用 "
            "task_plan(action=\"step_done\") 并写入结果摘要，失败时调用 step_fail。\n"
            "step_done 返回 completed_step、progress、next_step 和 plan_status。"
            "只要 plan_status=running 且 next_step 非空，就直接继续下一步，不要等待用户再次发送消息。\n"
            "当返回 completed、paused、failed 或 cancelled，或 next_step 为空时停止执行并给出最终总结。"
            "不得创建或编辑新的任务计划。"
        )

        started = False

        def start_plan() -> str:
            nonlocal started

            def activate(current, slot):
                if current["status"] != "running" or current["revision"] != plan["revision"]:
                    raise ConflictError("计划在等待会话期间已改变，未启动执行")
                for step in current["steps"]:
                    if step["status"] == "running":
                        reset_step(step)
                slot.change(phase="executing", step_id=(next_step or {}).get("step_id", ""))

            store.update(normalized_plan_id, transition=activate, executor_id=token, skip_unchanged=True)
            started = True
            return owner["integration_id"]

        def finish_plan() -> None:
            try:
                store.finish_execution(normalized_plan_id, token, startup_failed=not started)
            except PlanError:
                logging.getLogger(__name__).exception("Web 计划收束失败：%s", normalized_plan_id)

        try:
            source_events = self.stream_chat(
                name,
                normalized_session,
                control_prompt,
                cancel_event=cancel_event,
                run_id=run_id,
                task_plan_id=normalized_plan_id,
                task_plan_mode="agent_managed",
                source=normalized_source,
                client_id=client_id,
                on_finish=finish_plan,
                plan_start=start_plan,
            )
        except BaseException:
            if not started:
                store.finish_execution(normalized_plan_id, token, startup_failed=True)
            raise

        return source_events
