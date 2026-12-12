"""Compatibility import for the trusted sub-agent package runtime."""

from typing import TYPE_CHECKING

from agents._runtime.schema import *  # noqa: F401,F403

if TYPE_CHECKING:
    from .conclusions import conclusion_page as conclusion_page
    from .contracts import (
        AgentCancelledError as AgentCancelledError,
        AgentTimeoutError as AgentTimeoutError,
    )
    from .task_ledger import TaskLedger as TaskLedger

_DOMAIN_MODULES = ("runner", "queue", "service", "subagent_invocation", "external", "task_ledger", "coordinator", "conclusions", "controls", "budgets", "contracts")


def __getattr__(name: str):
    from importlib import import_module

    for module_name in _DOMAIN_MODULES:
        module = import_module(f"run.agents.{module_name}")
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(name)
