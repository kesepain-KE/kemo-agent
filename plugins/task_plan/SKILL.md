# task_plan

管理当前用户已保存的任务计划及其步骤。创建计划用 `task_plan` 子智能体（经 `agent_spawn`），本轮工作清单用 `todo`。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `plan_view` | 查看计划；省略 `plan_id` 时选择当前对话空间的活跃计划。 |
| `plan_list` | 列出当前对话空间的计划。 |
| `plan_edit` | 修改标题/描述/步骤补丁；必须带 `plan_id` 与 `revision`。 |
| `plan_revise_remaining` | 运行中重排/插入/删除剩余步骤；必须带 `plan_id`、`revision`、`steps`。 |
| `plan_step_done` | 手动维护步骤完成；必须带 `plan_id` 与 `step_id`，可附 `result`。 |
| `plan_step_fail` | 手动维护步骤失败；必须带 `plan_id`、`step_id`、`error`。 |
| `plan_step_retry` | 重试 failed/cancelled 步骤；必须带 `plan_id`、`step_id`、`revision`。 |
| `plan_step_reset` | 只重置步骤状态，不激活计划；必须带 `plan_id`、`step_id`、`revision`。 |
| `plan_step_skip` | 跳过 pending 的非关键步骤；必须带 `plan_id`、`step_id`、`revision`。 |
| `plan_abort` | 中止计划；省略 `plan_id` 时选择活跃计划。 |
| `plan_approve` | 批准待批准计划。 |
| `plan_pause` | 暂停计划。 |
| `plan_resume` | 恢复已暂停计划。 |

## 创建计划

创建使用 `task_plan` 子智能体，不是本工具的动作：

```json
{"agent":"task_plan","input":{"action":"create","goal":"用户想完成的目标","context":"相关背景与验收要求"}}
```

上例是 `agent_spawn` 的参数。收到 `queued`/`running` 只说明已提交，等待框架返回实际落库结果；`pending` 时停在审批点，获批后才执行。工具权限、技能与自动批准由框架注入。

## 使用原则

- 控制提示声明步骤由框架执行器维护（executor-managed）时，不得调用 `plan_step_done` 或 `plan_step_fail`，避免重复写入。
- 仅当主智能体手动维护步骤时，成功后立即用 `plan_step_done` 写入结果摘要并按 `next_step` 继续；失败用 `plan_step_fail` 记录并暂停。
- `plan_edit`、`plan_revise_remaining`、`plan_step_retry`、`plan_step_reset`、`plan_step_skip` 必须携带最近一次读取的 `revision`；版本变化时重新 `plan_view` 后再操作。
- 已完成步骤不得编辑、重置或删除。`plan_step_retry` 把 failed/cancelled 步骤恢复为 pending；只有计划 `auto_accept=true` 或用户配置 `task_plan.auto_retry_on_fix=true` 时，paused/failed 计划才自动恢复为 approved。`plan_step_reset` 不改变计划状态。
- 计划运行中普通 `plan_edit` 会被拒绝；调整未开始步骤使用 `plan_revise_remaining`。删除 pending 步骤为物理删除；`plan_step_skip` 只允许跳过 pending 的非关键步骤，持久化为 `skipped` 并满足后续依赖。
- `plan_*` 管理工具不能作为计划中的执行步骤。

## 状态与结果

计划状态：`pending`、`approved`、`running`、`paused`、`completed`、`failed`、`cancelled`。步骤状态：`pending`、`running`、`completed`、`failed`、`skipped`、`cancelled`。

- 所有工具返回 `ok`、`operation`；失败时 `error` 含 `code`/`category`/`message`/`repair_action`。
- `plan_view` 与状态变更成功返回完整 `plan`；`plan_list` 返回 `plans`/`total`。
- `plan_edit`/`plan_step_retry`/`plan_step_reset` 返回 `activated`/`reason`；`activated=true` 只表示计划恢复为 approved，仍由执行器原子领取为 running。
- `plan_step_done`/`plan_step_fail`/`plan_step_retry`/`plan_step_reset`/`plan_step_skip` 返回进度字段（`completed_step`/`progress`/`next_step`/`remaining_steps`/`plan_status`）。
- 统一返回 `current_step`、`completed`、`total`、`percent`、`blocked_reason`；版本冲突回执含 `current_revision` 与 `suggested_action=reload_plan_and_retry`。
