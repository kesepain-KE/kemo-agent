"""The tool has no authority outside its exact confirmed market task."""

from store.runtime.contracts import StoreError
from store.runtime.queue import invoke


def run(action: str, setup_stage=None, setup_status=None, evidence_ref=None, *, context: dict) -> dict:
    try:
        result = dict(invoke(
            context, action, setup_stage=setup_stage,
            setup_status=setup_status, evidence_ref=evidence_ref,
        ))
    except StoreError as exc:
        return {
            "ok": False,
            "operation": "store_manage",
            "code": exc.code,
            "effects": exc.effects,
            "error": {
                "code": exc.code,
                "category": "store_error",
                "message": str(exc),
                "repair_action": "inspect_market_task_or_stop",
            },
        }
    result["operation"] = "store_manage"
    if result.get("ok") is False and "error" not in result:
        result["error"] = {
            "code": str(result.get("code") or "store_error"),
            "category": "store_error",
            "message": "能力市场事务未能完成",
            "repair_action": "inspect_market_task_or_stop",
        }
    return result
