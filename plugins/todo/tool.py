from run.conversation import TodoError


def run(*, action, context, **arguments):
    apply = context.get("todo_apply")
    if apply is None:
        return {"ok": False, "error": "Todo 仅可在拥有当前 Run 的会话中调用"}
    try:
        return apply(action, **arguments, cancel_event=context["cancel_event"])
    except TodoError as error:
        return {"ok": False, "error": {"category": "todo_precondition", "message": str(error)}}
