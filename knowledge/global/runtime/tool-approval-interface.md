# 工具审批接口（预留，暂不实现）

`run/tools/approval.py` 是工具审批的预留位置。当前**不做工具审批**：默认实现恒放行，不读配置、不做 IO、不阻塞执行。个人智能首先要能跑起来，审批流程等以后再说。

## 三个接口

| 接口 | 作用 | 当前实现 |
|---|---|---|
| `describe_tool_call(tool_name, arguments, *, definition=None) -> str` | 一句话说清这次调用要做什么，给模型读 | 工具名 + 动作 + 目标资源 + 参数摘要；脱敏、截断 |
| `approval_context(tool_name, arguments, context, *, definition=None) -> dict` | 模型判断「要不要审批」所需的全部上下文 | 纯数据：`tool_name`、`permission`、`execution_mode`、`action`、`target`、`description`、`source`、`unattended`、`session_id`、`integration_id`、`task_id`、`task_plan_id`、`retry_recovery` |
| `check_tool_approval(tool_name, arguments, context, *, definition=None) -> ApprovalDecision` | 审批决定 | 恒返回 `ApprovalDecision("allow")` |

`ApprovalDecision(outcome: str, reason: str = "")`，`outcome` 取 `allow` / `confirm` / `deny`。

## 调用点

`run/tools/__init__.py` 的 `_execute_tool_impl`：参数校验 → 取消检查 → **`check_tool_approval`** → shell 默认超时注入 → `resolve_tool_timeout` → `reserve_tool_execution` → 真正执行。

三条工具入口（主对话 `run/tools/runtime.py`、子代理 `run/agents/model_loop.py`、任务计划 `run/tasks/plan_execution.py`）都汇到 `execute_tool`，因此都经过同一个调用点。这是未来启用审批时唯一需要改的地方：只改 `approval.py` 的默认实现 + 模型侧提示词/工具定义。

## 约定

- 将来审批要**嵌入模型**：模型读「描述接口 + 背景信息接口」的输出，自己判断，再通过审批接口的返回值或某个工具发起审批。
- 未来实现若抛异常，按「审批不可用」处理并拒绝执行（复用现有 `ToolError`，错误码 `TOOL_APPROVAL_ERROR`）；返回 `confirm` / `deny` 时用 `TOOL_APPROVAL_REQUIRED` / `TOOL_APPROVAL_DENIED`。
- 这是**单次调用的审批**，与 `run/config/source_policy.py` 的 `plugin_permissions`（工具名单过滤，回答「这个工具本轮能不能用」）不是一回事；与 `run/tools/runtime.py` 的 `requires_confirmation`（转后台移交确认）也不是一回事。三者不要混用。
