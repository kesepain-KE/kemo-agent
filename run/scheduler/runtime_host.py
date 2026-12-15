"""用于 CronScheduler 和外部消息传输的长时间运行主机。"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import threading
from typing import Any, Callable

from cron.scheduler import (
    CronScheduler,
    cleanup_old_system_tasks,
    ensure_expand_task,
    ensure_session_sweep_task,
    ensure_memory_maintenance_tasks,
    ensure_memory_promotion_task,
    ensure_perception_task,
    recover_all,
)
from cron.collector import COLLECTION_ACTIONS, CollectorSupervisor, collector_status
from message.identity import IdentityResolver
from message.discovery import discover_message_plugins
from message.plugin import FileMessageTransport
from message.plugin_contracts import MessagePluginIssue
from message.router import MessageRouter, RouteResult
from message.state import ProcessedMessageStore
from message.transport import (
    MockTransport,
    RegisteredTransport,
    Transport,
    TransportPolicy,
    TransportRegistrationError,
    TransportRegistry,
)
from provider.factory import create_provider
from run.config import read_json_object, read_yaml_object, system_update_rate
from run.history import HistorySummaryScheduler
from run.scheduler.maintenance import MaintenanceScheduler
from run.tasks import TaskPlanScheduler
from run.tools import ToolRegistry, discover_tools
from run.config import list_users
from run.infra import record_runtime_event


_HOST_STATES = frozenset({"stopped", "starting", "running", "stopping", "failed"})
DEFAULT_SHUTDOWN_TIMEOUT = 10.0
DEFAULT_PROCESSED_MESSAGE_LIMIT = 2000


def _positive_seconds(value: Any, fallback: float) -> float:
    if isinstance(value, bool):
        return fallback
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return fallback
    return seconds if seconds >= 1 else fallback


def _positive_int(value: Any, fallback: int) -> int:
    if isinstance(value, bool):
        return fallback
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return number if number >= 1 else fallback


def _cron_poll_interval(config: dict[str, Any]) -> float:
    """Poll often enough to honor the shortest global collection task."""

    cron_config = config.get("cron") or {}
    if not isinstance(cron_config, dict):
        cron_config = {}
    poll = _positive_seconds(cron_config.get("poll_interval", 30), 30.0)
    sense = system_update_rate(config, "sense_update_rate")
    expand = system_update_rate(config, "expand_update_rate")
    return max(1.0, min(poll, sense, expand))


@dataclass(slots=True)
class ComponentStatus:
    name: str
    kind: str
    state: str = "registered"
    last_error: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "state": self.state,
            "last_error": dict(self.last_error) if self.last_error else None,
        }


class RuntimeHost:
    """Own the lifecycle of message routing, transports and cron scheduling."""

    def __init__(
        self,
        root: Path,
        *,
        config: dict[str, Any] | None = None,
        message_config: dict[str, Any] | None = None,
        registry: TransportRegistry | None = None,
        provider_factory: Callable[[dict[str, Any]], Any] = create_provider,
        tool_registry_factory: Callable[[Path, str], ToolRegistry] = discover_tools,
        cron_scheduler: CronScheduler | None = None,
        maintenance_scheduler: MaintenanceScheduler | None = None,
        history_summary_scheduler: HistorySummaryScheduler | None = None,
        task_plan_scheduler: TaskPlanScheduler | None = None,
        router: MessageRouter | None = None,
        on_result: Callable[[RouteResult], None] | None = None,
        on_error: Callable[[str, BaseException], None] | None = None,
    ) -> None:
        self.root = root.resolve()
        self.config = config or read_yaml_object(
            self.root / "config" / "global_config.yaml"
        )
        self.message_config = (
            message_config
            if message_config is not None
            else read_json_object(
                self.root / "config" / "message_config.json",
                allow_empty=True,
            )
        )
        self.registry = registry or TransportRegistry()
        self.provider_factory = provider_factory
        self.tool_registry_factory = tool_registry_factory
        self.on_result = on_result
        self.on_error = on_error
        self._message_plugin_issues: list[MessagePluginIssue] = []
        plugin_transports, discovery_issues = discover_message_plugins(self.root)
        self._message_plugin_issues.extend(discovery_issues)
        for transport in plugin_transports:
            try:
                self.registry.register(transport, transport.policy)
            except Exception as exc:
                self._message_plugin_issues.append(
                    MessagePluginIssue(
                        transport.config.directory.name,
                        transport.config.directory,
                        str(exc),
                    )
                )

        host_config = self.config.get("runtime_host") or {}
        runtime_message_config = self.config.get("message") or {}
        cron_config = self.config.get("cron") or {}
        self.background_enabled = bool(
            host_config.get("enable_background_scheduler", True)
        )
        self.cron_enabled = self.background_enabled and bool(
            cron_config.get("enabled", True)
        )
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self._state = "stopped"
        self._components: dict[str, ComponentStatus] = {}

        self.resolver = IdentityResolver.from_config(self.root, self.message_config)
        if router is None:
            self.router = MessageRouter(
                self.root,
                self.resolver,
                self.registry,
                max_workers=int(runtime_message_config.get("max_workers", 8)),
                max_queued_messages=int(
                    runtime_message_config.get("max_queued_messages", 20)
                ),
                processed_message_limit=DEFAULT_PROCESSED_MESSAGE_LIMIT,
                provider_factory=provider_factory,
                tool_registry_factory=tool_registry_factory,
                on_result=self._handle_result,
                on_error=self._handle_error,
            )
        else:
            if self.on_result is None:
                self.on_result = router.on_result
            if self.on_error is None:
                self.on_error = router.on_error
            router.on_result = self._handle_result
            router.on_error = self._handle_error
            self.router = router
        self.cron = cron_scheduler or CronScheduler(
            self.root,
            poll_interval=_cron_poll_interval(self.config),
            config=self.config,
            provider_factory=provider_factory,
            tool_registry_factory=tool_registry_factory,
            on_error=self._handle_error,
            transport_registry=self.router.transports,
            excluded_system_actions=COLLECTION_ACTIONS,
        )
        self.collector = CollectorSupervisor(self.root) if cron_scheduler is None else None
        summary_config = self.config.get("history_summary") or {}
        if not isinstance(summary_config, dict):
            summary_config = {}
        raw_retry_delays = summary_config.get(
            "retry_delays_seconds", [30, 120, 600, 1800]
        )
        if not isinstance(raw_retry_delays, list):
            raw_retry_delays = [30, 120, 600, 1800]
        retry_delays = tuple(
            int(value)
            for value in raw_retry_delays
            if isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value >= 1
        ) or (30, 120, 600, 1800)
        self.maintenance = maintenance_scheduler or MaintenanceScheduler(
            self.root,
            poll_interval=_positive_seconds(cron_config.get("poll_interval", 30), 30.0),
            provider_factory=provider_factory,
            tool_registry_factory=tool_registry_factory,
            on_error=self._handle_error,
            history_summary_enabled=False,
            summary_max_attempts=_positive_int(
                summary_config.get("max_attempts", 5), 5
            ),
            summary_retry_delays=retry_delays,
        )
        summary_processor = getattr(self.maintenance, "process_next_summary", None)
        if not callable(summary_processor):
            summary_processor = lambda _user: {
                "claimed": 0,
                "processed": [],
                "failed": [],
            }
        self.history_summaries = (
            history_summary_scheduler
            or HistorySummaryScheduler(
                self.root,
                processor=summary_processor,
                poll_interval=_positive_seconds(
                    summary_config.get("poll_interval", 5), 5.0
                ),
                max_jobs_per_cycle=_positive_int(
                    summary_config.get("max_jobs_per_cycle", 1), 1
                ),
                on_error=self._handle_error,
            )
        )
        self.task_plans = task_plan_scheduler or TaskPlanScheduler(
            self.root,
            poll_interval=_positive_seconds(
                5.0, 5.0
            ),
            provider_factory=provider_factory,
            tool_registry_factory=tool_registry_factory,
            transport_registry=self.router.transports,
            on_error=self._handle_error,
        )
        self._components["router"] = ComponentStatus("router", "router")
        self._components["background"] = ComponentStatus(
            "background", "scheduler_group"
        )
        self._components["cron"] = ComponentStatus("cron", "scheduler")
        self._components["collector"] = ComponentStatus("collector", "worker_process")
        self._components["maintenance"] = ComponentStatus(
            "maintenance", "scheduler"
        )
        self._components["history_summaries"] = ComponentStatus(
            "history_summaries", "scheduler"
        )
        self._components["task_plans"] = ComponentStatus(
            "task_plans", "scheduler"
        )
        for item in self.registry.items():
            self._components[f"transport:{item.transport.name}"] = ComponentStatus(
                item.transport.name,
                "message_plugin"
                if isinstance(item.transport, FileMessageTransport)
                else "transport",
            )
        for issue in self._message_plugin_issues:
            self._components[f"message_plugin:{issue.name}"] = ComponentStatus(
                issue.name,
                "message_plugin",
                state="failed",
                last_error={
                    "message": issue.error,
                    "exception_type": "MessagePluginError",
                },
            )

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def running(self) -> bool:
        return self.state == "running"

    def register_transport(
        self, transport: Transport, policy: TransportPolicy | None = None
    ) -> RegisteredTransport:
        with self._lock:
            if self._state not in {"stopped", "failed"}:
                raise RuntimeError("宿主运行期间不能注册 Transport")
            item = self.registry.register(transport, policy)
            self._components[f"transport:{transport.name}"] = ComponentStatus(
                transport.name, "transport"
            )
            return item

    def check_message_transport(self, platform: str, bound_user: str) -> dict[str, Any]:
        """Run an explicit health check for one user-bound folder transport."""

        item = self.registry.get(platform)
        transport = item.transport
        if not isinstance(transport, FileMessageTransport):
            raise RuntimeError(f"Transport 不是外部消息文件夹插件：{platform}")
        if transport.config.bound_user != bound_user:
            raise PermissionError("外部消息模块未绑定当前用户")
        return transport.check_health()

    def remove_message_transport(self, platform: str, bound_user: str) -> None:
        """Stop and unregister one folder transport before its files are deleted."""

        try:
            item = self.registry.get(platform)
        except TransportRegistrationError:
            return
        transport = item.transport
        if not isinstance(transport, FileMessageTransport):
            raise RuntimeError(f"Transport 不是外部消息文件夹插件：{platform}")
        if transport.config.bound_user != bound_user:
            raise PermissionError("外部消息模块未绑定当前用户")
        transport.stop()
        item.state = "stopped"
        self.registry.unregister(platform)
        with self._lock:
            self._components.pop(f"transport:{platform}", None)

    def start(self) -> None:
        with self._lock:
            if self._state in {"starting", "running"}:
                return
            if self._state == "stopping":
                raise RuntimeError("宿主正在停止")
            self._state = "starting"
            self._stop_event.clear()

        try:
            if self.cron_enabled:
                for user in list_users(self.root):
                    cleanup_old_system_tasks(self.root, user)
            recover_all(self.root)
            self._recover_message_state()

            if self.cron_enabled:
                ensure_memory_maintenance_tasks(self.root, self.config)
                ensure_memory_promotion_task(self.root)
                ensure_perception_task(self.root, self.config)
                ensure_expand_task(self.root, self.config)
                ensure_session_sweep_task(self.root)

            self._set_component("router", "starting")
            self.router.start()
            self._set_component("router", "running")

            for item in self.registry.items():
                self._start_transport(item)

            if self.background_enabled:
                self._set_component("background", "starting")
                self._set_component("maintenance", "starting")
                self.maintenance.start()
                self._set_component("maintenance", "running")
                self._set_component("history_summaries", "starting")
                self.history_summaries.start()
                self._set_component("history_summaries", "running")
                self._set_component("task_plans", "starting")
                self.task_plans.start()
                self._set_component("task_plans", "running")
            else:
                self._set_component("background", "stopped")
                self._set_component("maintenance", "stopped")
                self._set_component("history_summaries", "stopped")
                self._set_component("task_plans", "stopped")

            if self.cron_enabled:
                self._set_component("cron", "starting")
                self.cron.start()
                self._set_component("cron", "running")
                if self.collector is not None:
                    self._set_component("collector", "starting")
                    self.collector.start()
                    self._set_component("collector", "running")
            else:
                self._set_component("cron", "stopped")
                self._set_component("collector", "stopped")

            if self.background_enabled:
                self._set_component("background", "running")

            with self._lock:
                self._state = "running"
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            self._handle_error("host", exc)
            with self._lock:
                self._state = "failed"
            self.stop()
            with self._lock:
                self._state = "failed"
            raise

    def stop(self) -> None:
        with self._lock:
            if self._state == "stopped":
                return
            if self._state == "stopping":
                return
            previous = self._state
            self._state = "stopping"
            self._stop_event.set()

        try:
            self.task_plans.stop(timeout=DEFAULT_SHUTDOWN_TIMEOUT)
            self._set_component("task_plans", "stopped")
        except Exception as exc:
            self._set_component("task_plans", "failed", exc)

        for item in reversed(self.registry.items()):
            key = f"transport:{item.transport.name}"
            try:
                item.transport.stop()
                item.state = "stopped"
                self._set_component(key, "stopped")
            except Exception as exc:
                item.state = "failed"
                item.last_error = self._error_payload(exc)
                self._set_component(key, "failed", exc)

        try:
            self.router.stop(wait=True)
            self._set_component("router", "stopped")
        except Exception as exc:
            self._set_component("router", "failed", exc)

        try:
            self.cron.stop(timeout=DEFAULT_SHUTDOWN_TIMEOUT)
            self._set_component("cron", "stopped")
        except Exception as exc:
            self._set_component("cron", "failed", exc)

        try:
            if self.collector is not None:
                self.collector.stop(timeout=DEFAULT_SHUTDOWN_TIMEOUT)
            self._set_component("collector", "stopped")
        except Exception as exc:
            self._set_component("collector", "failed", exc)

        try:
            self.maintenance.stop(timeout=DEFAULT_SHUTDOWN_TIMEOUT)
            self._set_component("maintenance", "stopped")
        except Exception as exc:
            self._set_component("maintenance", "failed", exc)

        try:
            self.history_summaries.stop(timeout=DEFAULT_SHUTDOWN_TIMEOUT)
            self._set_component("history_summaries", "stopped")
        except Exception as exc:
            self._set_component("history_summaries", "failed", exc)

        if (
            self._components["cron"].state == "stopped"
            and self._components["collector"].state == "stopped"
            and self._components["maintenance"].state == "stopped"
            and self._components["history_summaries"].state == "stopped"
            and self._components["task_plans"].state == "stopped"
        ):
            self._set_component("background", "stopped")

        with self._lock:
            if previous != "failed":
                self._state = "stopped"

    def wait(self, timeout: float | None = None) -> bool:
        """Wait until stop is requested. Returns True if stopped by signal."""
        return self._stop_event.wait(timeout)

    def status(self) -> dict[str, Any]:
        with self._lock:
            components = {
                key: value.to_dict() for key, value in self._components.items()
            }
            return {
                "state": self._state,
                "components": components,
                "history_summaries": self.history_summaries.status(),
                "task_plans": self.task_plans.status(),
                "collector": collector_status(self.root) if self.collector is not None else {},
            }

    def _start_transport(self, item: RegisteredTransport) -> None:
        name = item.transport.name
        key = f"transport:{name}"
        item.state = "starting"
        self._set_component(key, "starting")
        try:
            item.transport.start(
                lambda envelope: self._accept_message(envelope),
                self._handle_error,
            )
            item.state = "running"
            item.last_error = None
            self._set_component(key, "running")
        except Exception as exc:
            item.state = "failed"
            item.last_error = self._error_payload(exc)
            self._set_component(key, "failed", exc)
            self._handle_error(name, exc)

    def _accept_message(self, envelope):
        if self.state not in {"starting", "running"}:
            raise RuntimeError("运行主机未运行，消息未提交")
        future = self.router.submit(envelope)
        future.add_done_callback(
            lambda item: self._future_done(envelope.platform, item)
        )
        return future

    def _future_done(self, platform: str, future) -> None:
        try:
            future.result()
        except BaseException as exc:
            if not isinstance(exc, (KeyboardInterrupt, SystemExit)):
                self._handle_error(platform, exc)

    def _recover_message_state(self) -> None:
        for user in list_users(self.root):
            try:
                ProcessedMessageStore(
                    self.root,
                    user,
                    max_entries=DEFAULT_PROCESSED_MESSAGE_LIMIT,
                ).recover_interrupted()
            except Exception as exc:
                self._handle_error(f"message_state:{user}", exc)

    def _handle_result(self, result: RouteResult) -> None:
        try:
            registered = self.registry.get(result.envelope.platform)
            finalize = getattr(registered.transport, "finalize", None)
            if callable(finalize):
                finalize(result)
        except Exception as exc:
            self._handle_error(result.envelope.platform, exc)
        if self.on_result is not None:
            try:
                self.on_result(result)
            except Exception as exc:
                self._handle_error("result_callback", exc)

    def _handle_error(self, component: str, exc: BaseException) -> None:
                # 只有显式的生命周期故障才会更新组件的运行状况。  单个
                # 路由消息或 Cron 任务可能会失败，而不意味着传输或
                # 调度程序进程本身已停止。
        if component in self._components:
            self._set_component(component, "failed", exc)
        if self.on_error is not None:
            try:
                self.on_error(component, exc)
            except Exception as error:
                logging.getLogger(__name__).warning("Runtime error callback failed (%s)", type(error).__name__)

    @staticmethod
    def _error_payload(exc: BaseException) -> dict[str, str]:
        return {
            "message": str(exc),
            "exception_type": type(exc).__name__,
        }

    def _set_component(
        self, key: str, state: str, exc: BaseException | None = None
    ) -> None:
        with self._lock:
            item = self._components.get(key)
            changed = item is None or item.state != state
            if item is None:
                item = ComponentStatus(key, "component")
                self._components[key] = item
            item.state = state
            item.last_error = self._error_payload(exc) if exc is not None else None
        if changed or exc is not None:
            component_kind = key.split(":", 1)[0]
            if component_kind not in {"router", "background", "cron", "maintenance", "history_summaries", "task_plans", "transport", "message_plugin"}:
                component_kind = "component"
            record_runtime_event(
                self.root, "__system__", category="backend", name="runtime_" + component_kind,
                status=state, error_type=type(exc).__name__ if exc is not None else "",
            )


def build_host(
    root: Path,
    *,
    include_mock: bool = False,
    mock_policy: TransportPolicy | None = None,
) -> RuntimeHost:
    """Build a RuntimeHost from global config for CLI/background startup."""
    base = root.resolve()
    config = read_yaml_object(base / "config" / "global_config.yaml")
    message_config = read_json_object(
        base / "config" / "message_config.json",
        allow_empty=True,
    )
    registry = TransportRegistry()
    if include_mock:
        registry.register(MockTransport(), mock_policy)
    return RuntimeHost(
        base,
        config=config,
        message_config=message_config,
        registry=registry,
    )
