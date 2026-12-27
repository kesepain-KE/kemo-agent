"""Shared retry classification and the subagent run-level retry loop.

The run-level budget belongs to one interruption sequence inside one subagent
Run: ``MAX_RETRIES`` is five and ``MAX_ATTEMPTS`` is therefore six.  A later
interruption, or a new Run started by the user, receives a fresh budget.  This
package never persists a conversation-wide retry counter.  The main
conversation shares the classification helpers and retries Provider requests
in its own request-level loop.

Transport retries keep their own request-level budgets.  They may stop an
outer retry only by setting ``retry_budget_exhausted``.  Attempt-local repair
loops (tool argument repair and context compression) also keep their own
budgets; when they fail, their terminal error flows into this package.
"""

from run.retry.loop import RetryLedger, RunAttemptContext, run_attempts
from run.retry.recovery import MAX_RECOVERY_CALLS, MAX_RECOVERY_CHARS
from run.retry.tool_dedup import AttemptToolDedup, attempt_dedup_policy
from run.retry.policy import (
    BUDGET_EXHAUSTED,
    MAX_ATTEMPTS,
    MAX_RETRIES,
    FailureView,
    HOST_CONTROL_EXCEPTIONS,
    attempt_budget,
    backoff_seconds,
    mark_retry_exhausted,
    must_commit_now,
    raise_if_host_exception,
    retry_reason,
    retrying_event,
    should_retry,
    should_retry_new_run,
    view_from_event,
    view_from_error,
    view_from_exception,
)

__all__ = [
    "BUDGET_EXHAUSTED",
    "AttemptToolDedup",
    "attempt_dedup_policy",
    "MAX_ATTEMPTS",
    "MAX_RETRIES",
    "MAX_RECOVERY_CALLS",
    "MAX_RECOVERY_CHARS",
    "FailureView",
    "HOST_CONTROL_EXCEPTIONS",
    "RetryLedger",
    "RunAttemptContext",
    "attempt_budget",
    "backoff_seconds",
    "mark_retry_exhausted",
    "must_commit_now",
    "raise_if_host_exception",
    "retry_reason",
    "retrying_event",
    "run_attempts",
    "should_retry",
    "should_retry_new_run",
    "view_from_event",
    "view_from_error",
    "view_from_exception",
]
