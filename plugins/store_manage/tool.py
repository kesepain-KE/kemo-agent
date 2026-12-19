"""The tool has no authority outside its exact confirmed market task."""

from store.runtime.contracts import StoreError
from store.runtime.queue import invoke


def run(action: str, setup_stage=None, setup_status=None, evidence_ref=None, *, context: dict) -> dict:
    try:
        return invoke(context, action, setup_stage=setup_stage, setup_status=setup_status, evidence_ref=evidence_ref)
    except StoreError as exc:
        return {"ok": False, "code": exc.code, "effects": exc.effects}
