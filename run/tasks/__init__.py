"""Task-plan storage, mutation, execution and scheduling domain."""

from typing import TYPE_CHECKING

from run.tasks.execution_support import _next_step as next_plan_step

if TYPE_CHECKING:
    from run.tasks.boundary import TaskPlanCreationBoundary as TaskPlanCreationBoundary
    from run.tasks.completion_evidence import (
        EvidenceRequired as EvidenceRequired, completion_receipt as completion_receipt, current_step as current_step,
    )
    from run.tasks.execution_lease import (
        ExecutionBusy as ExecutionBusy, StaleExecution as StaleExecution, new_owner as new_owner,
        owner_dead as owner_dead, reset_step as reset_step,
    )

_DOMAIN_MODULES = (
    "boundary", "store", "prompt_selection", "mutations", "executor", "service", "scheduler",
    "completion_evidence", "execution_lease",
)


def __getattr__(name: str):
    from importlib import import_module

    for module_name in _DOMAIN_MODULES:
        module = import_module(f"run.tasks.{module_name}")
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(name)
