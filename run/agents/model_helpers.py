"""Small request/recovery helpers for the sub-agent model loop."""
from __future__ import annotations

from provider.protocol.models import ReasoningConfig
from run.agents.retry_policy import _AgentRetryState, _agent_recovery_records


def request_reasoning(reasoning_selection) -> ReasoningConfig | None:
    request_reasoning = None
    if reasoning_selection.enabled and reasoning_selection.capabilities is not None:
        declared = reasoning_selection.capabilities.reasoning
        return_mode = next(
            (mode for mode in ("content", "auto", "summary", "none") if mode in declared.returns),
            None,
        )
        context_mode = next((
            mode for mode in ("auto", "none", "current_turn", "all_turns")
            if mode in declared.contexts and (mode != "all_turns" or declared.persisted_state)
        ), None)
        if return_mode is not None and context_mode is not None:
            request_reasoning = ReasoningConfig.model_validate({
                "enabled": True, "effort": reasoning_selection.effort,
                "return": return_mode, "context": context_mode,
            })
    return request_reasoning


def committed_tools(retry_state: _AgentRetryState, recovery_signatures_at_start: set[str],
                    tool_records: list[dict]) -> list[dict]:
    current_tool_ids = {
        str(record.get("id") or "") for record in tool_records if isinstance(record, dict)
    }
    return [
        *_agent_recovery_records(
            {
                signature: value
                for signature, value in retry_state.recovery.items()
                if signature in recovery_signatures_at_start
            },
            exclude_ids=current_tool_ids,
        ),
        *tool_records,
    ]
