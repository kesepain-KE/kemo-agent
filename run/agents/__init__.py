"""Compatibility import for the trusted sub-agent package runtime."""

from typing import TYPE_CHECKING

from agents._runtime.schema import *  # noqa: F401,F403

if TYPE_CHECKING:
    from .conclusions import conclusion_page as conclusion_page
    from .contracts import (
        AgentCancelledError as AgentCancelledError,
        AgentTimeoutError as AgentTimeoutError,
    )
    from .task_ledger import (
        FINAL_TASK_STATUSES as FINAL_TASK_STATUSES,
        SessionExecutionBusyError as SessionExecutionBusyError,
        TaskLedger as TaskLedger,
        refresh_closed_execution as refresh_closed_execution,
    )

_DOMAIN_MODULES = ("runner", "queue", "service", "subagent_invocation", "external", "task_ledger", "coordinator", "conclusions", "controls", "budgets", "contracts")


def ensure_session_execution_available(root, user, source, session_id):
    """Resolve the ledger check at acquisition, not when the writer is created."""
    from .task_ledger import ensure_session_execution_available as check
    check(root, user, source, session_id)


def __getattr__(name: str):
    from importlib import import_module

    if name in {"FINAL_TASK_STATUSES", "SessionExecutionBusyError", "TaskLedger", "refresh_closed_execution"}:
        return getattr(import_module("run.agents.task_ledger"), name)
    for module_name in _DOMAIN_MODULES:
        module = import_module(f"run.agents.{module_name}")
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(name)
