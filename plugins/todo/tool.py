from run.conversation import TodoError


def run(*, action, context, **arguments):
    apply = context.get("todo_apply")
    if apply is None:
        return {
            "ok": False,
            "operation": "todo",
            "error": {
                "code": "todo_unavailable",
                "category": "todo_precondition",
                "message": "Todo 仅可在拥有当前 Run 的会话中调用",
                "repair_action": "use_current_run_session",
            },
        }
    try:
        result = apply(action, **arguments, cancel_event=context["cancel_event"])
    except TodoError as error:
        return {"ok": False, "operation": "todo", "error": error.detail()}
    if isinstance(result, dict):
        result.setdefault("operation", "todo")
    return result
