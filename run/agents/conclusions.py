"""Small, public delivery contract; tool history belongs to the workbench."""
from __future__ import annotations

import json
import re
from itertools import islice
from typing import Any

from run.agents.public_trace import public_tool_data, redact_business_data


def numeric_usage(value):
    return {k: v for k, v in (value or {}).items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)}


def conclusion_data(value: Any) -> Any:
    """Legacy bounded projection for old records and ancillary receipt fields."""
    return public_tool_data(value, hide_private_fields=False)


def project_conclusion(value: Any) -> tuple[Any, dict[str, Any]]:
    """Keep the bounded preview typed; report omissions outside business data."""
    chars, nodes = 16000, 512
    count = 0
    omissions: list[dict[str, Any]] = []

    def omitted(path: str, total: int, returned: int) -> None:
        nonlocal count
        count += 1
        if len(omissions) < 8:
            omissions.append({
                "path": path if len(json.dumps(path, ensure_ascii=False)) <= 1024 else None,
                "total": total, "returned": returned,
            })

    def preview(item: Any, path: str = "", depth: int = 0) -> Any:
        nonlocal chars, nodes
        nodes -= 1
        if isinstance(item, (dict, list)):
            chars -= 2
            pairs = item.items() if isinstance(item, dict) else enumerate(item)
            result: Any = {} if isinstance(item, dict) else []
            for key, child in islice(pairs, 80):
                if depth >= 8 or nodes <= 0 or (isinstance(key, str) and len(key) > 160):
                    break
                prefix = (2 if result else 0) + (
                    len(json.dumps(key, ensure_ascii=False)) + 2 if isinstance(key, str) else 0
                )
                minimum = 2 if isinstance(child, (dict, list, str)) else len(json.dumps(child))
                if chars < prefix + minimum:
                    break
                chars -= prefix
                token = str(key).replace("~", "~0").replace("/", "~1")
                data = preview(child, f"{path}/{token}", depth + 1)
                if isinstance(result, dict):
                    result[key] = data
                else:
                    result.append(data)
            if len(item) > len(result):
                omitted(path, len(item), len(result))
            return result
        if isinstance(item, str):
            limit = chars - 2
            text = item[:limit]
            size = len(json.dumps(text, ensure_ascii=False))
            if size > chars:
                # An escaped JSON character can occupy up to six characters.
                text = text[:limit // 6]
                size = len(json.dumps(text, ensure_ascii=False))
            chars -= size
            if len(item) > len(text):
                omitted(path, len(item), len(text))
            return text
        chars -= len(json.dumps(item))
        return item

    data = preview(redact_business_data(value))
    if count:
        return data, {"state": "truncated", "omission_count": count, "omissions": omissions}
    return data, {"state": "complete"}


def conclusion_page(value: dict[str, Any], pointer: str, offset: int) -> dict[str, Any]:
    """Read a redacted JSON subtree, with bounded chunks for large selections."""
    from run.tools import MAX_TOOL_RESULT_CHARS

    if len(pointer) > 2048 or (pointer and not pointer.startswith("/")) or re.search(r"~(?![01])", pointer):
        raise ValueError("result_pointer 必须是有效的 JSON Pointer")
    if type(offset) is not int or offset < 0:
        raise ValueError("offset 必须是非负整数")
    data = redact_business_data(value)
    for token in pointer.split("/")[1:]:
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(data, dict) and key in data:
            data = data[key]
            continue
        if (isinstance(data, list) and re.fullmatch(r"0|[1-9][0-9]*", key)
                and len(key) <= len(str(len(data))) and int(key) < len(data)):
            data = data[int(key)]
            continue
        raise ValueError("result_pointer 未指向结果中的字段或数组元素")
    text = json.dumps(data, ensure_ascii=False, allow_nan=False)
    # Leave room for quoting the chunk and wrapping it in a tool receipt.
    limit = MAX_TOOL_RESULT_CHARS // 4
    if offset == 0 and len(text) <= limit:
        return {"format": "json", "data": data}
    if offset >= len(text):
        raise ValueError("offset 超出了所选结果的长度")
    end = min(offset + limit, len(text))
    return {"format": "json_chunk", "json_chunk": text[offset:end],
            "offset": offset, "next_offset": end if end < len(text) else None,
            "total_chars": len(text)}


def cancellation_state(snapshot: dict[str, Any]) -> dict[str, Any]:
    error = snapshot.get("error") or {}
    status = snapshot.get("status")
    fields = {}
    if error.get("user_cancel_requested") or status in {"cancelled", "cancelling"}:
        if error.get("process_terminated") is True:
            state = "exited"
            message = ("本地执行已确认退出；这不代表已撤销先前副作用。" if snapshot.get("started_at")
                       else "任务在排队时取消，未启动执行。")
        elif error.get("process_terminated") is False:
            state, message = "still_running", "已请求中断，底层执行仍在运行。"
        else:
            state, message = "requested", "已请求中断，尚未确认底层执行退出。"
        fields.update(cancel_state=state, message=message)
    if str(snapshot.get("agent") or "").startswith("external:") and status in {"failed", "cancelled", "cancelling"}:
        fields["remote_exit_confirmed"] = False
        fields["message"] = (fields.get("message", "") + " 外部调用未能核实远端是否退出。").strip()
    return fields


def delivery(snapshot: dict[str, Any]) -> dict[str, Any]:
    result = snapshot.get("result")
    result_usage = None
    if result is not None and hasattr(result, "data"):
        result = getattr(result, "data")
    elif (
        "execution_live" not in snapshot
        and isinstance(result, dict) and "data" in result and "agent" in result
    ):
        # Durable task records already contain business data. Only scheduler
        # snapshots still carry the runtime result envelope.
        result_usage = result.get("usage")
        result = result["data"]
    data, integrity = result, None
    if result is not None:
        if "execution_live" not in snapshot:
            data, integrity = project_conclusion(result)
        elif (integrity := snapshot.get("result_integrity")) is None:
            data, integrity = conclusion_data(result), {"state": "unknown"}
    response = {
        "ok": snapshot.get("status") in {"queued", "running", "completed", "cancelling"},
        "task_id": snapshot.get("id", snapshot.get("task_id", "")),
        "agent": snapshot.get("agent", ""),
        "status": snapshot.get("status", ""),
        "run_count": snapshot.get("run_count", 1),
        "resumable": bool(snapshot.get("resumable")) and (
            snapshot.get("status") in {"timed_out", "tool_limit"}
            or (snapshot.get("status") == "failed"
                and (snapshot.get("error") or {}).get("code") == "output_truncated")
        ),
        "data": data,
    }
    if integrity is not None:
        response["result_integrity"] = integrity
    for key in ("submission_order", "usage", "error", "budget", "progress", "stop_reason", "background_jobs", "origin_task_id", "plan"):
        if snapshot.get(key) is not None:
            response[key] = numeric_usage(snapshot[key]) if key == "usage" else conclusion_data(snapshot[key])
    if "usage" not in response and result_usage is not None:
        response["usage"] = numeric_usage(result_usage)
    if not response.get("stop_reason"):
        reason = (snapshot.get("error") or {}).get("stop_reason") or {
            "tool_limit": "tool_budget_exhausted", "timed_out": "timeout",
            "timed_out_running": "timeout", "failed": "execution_error",
            "cancelled": "cancelled", "interrupted": "interrupted",
        }.get(str(snapshot.get("status") or ""))
        if reason:
            response["stop_reason"] = reason
    from run.agents.budgets import legacy_tool_stop
    if legacy_tool_stop(snapshot):
        response["resume_candidate"] = True
        response["message"] = "旧版工具额度失败记录；可显式 resume，仍须通过最新安全点、定义、权限及退出核验。"
    if snapshot.get("status") in {"failed", "interrupted"}:
        response["ok"] = False
    response.update(cancellation_state(snapshot))
    return response


def notification(snapshot: dict[str, Any]) -> dict[str, Any]:
    response = delivery(snapshot)
    response["result"] = response.pop("data")
    return response
