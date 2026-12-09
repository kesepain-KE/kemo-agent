"""The tool has no authority outside its exact confirmed market task."""

from store.runtime.contracts import StoreError
from store.runtime.queue import invoke


def run(action: str, *, context: dict) -> dict:
    try:
        return invoke(context, action)
    except StoreError as exc:
        return {"ok": False, "code": exc.code, "effects": exc.effects}
