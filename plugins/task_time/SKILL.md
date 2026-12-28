# task_time

管理北京时间 cron 定时任务工具族。自然语言定时需求必须先经 `time_plan` 子代理解析，禁止主智能体直接猜测调度参数。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `schedule_list` | 列出当前用户定时任务；可按标题子串 `query` 过滤。 |
| `schedule_get` | 查询单个任务；`task_id` 必填，可选 `history_limit`。 |
| `schedule_history` | 查询任务执行历史；`task_id` 必填，`history_limit` 默认 10。 |
| `schedule_create` | 创建任务；`title`、`prompt` 必填，`type` 默认 daily；支持时间/日期/间隔/次数/超时/`retry` 配置。 |
| `schedule_update` | 修改任务字段、状态或重试/超时配置；`clear_*` 与正值互斥。 |
| `schedule_delete` | 删除任务。 |

## 自然语言调度管道

| 场景 | 正确路径 | 禁止 |
|---|---|---|
| 自然语言创建 | `agent_spawn(agent=time_plan)` → `schedule_create` | 直接猜 `type`/`time`/`interval_seconds`/`next_run_at` |
| 自然语言修改 | `schedule_get` → `agent_spawn(agent=time_plan, input.action=edit)` → `schedule_update` | 主智能体自行计算新时间 |
| 删除 | `schedule_get` → 核对目标 → `schedule_delete` | 未核对就删除 |
| 程序已确定完整参数 | 直接 `schedule_create`/`schedule_update` | — |

`time_plan` 生成的 `prompt` 必须自包含，因为 cron 执行时没有创建任务时的对话上下文。

## 调度字段

- 类型：`daily`（`time` 北京时间 HH:MM）、`weekly`（`weekdays`+`time`/`times`）、`monthly`（`month_days`+`time`/`times`）、`once`（`next_run_at` 北京时间 ISO 8601）、`recurring`（`interval_seconds>=60`）。
- `times` 可设置每日多个时刻；`start_date`/`end_date` 首尾包含；`max_runs` 限制成功次数；更新时 `clear_max_runs=true` 清除上限，与 `max_runs` 互斥。
- 单次执行超时收敛在嵌套 `timeout` 对象：`timeout: {"seconds": 1..86400}`、`timeout: {"no_timeout": true}`（取消总时限）、更新时 `timeout: {"clear_timeout": true}`（恢复继承全局默认）三选一；省略时新建继承 `agent_runtime.default_timeout`，更新保留原设置。
- 失败重试用嵌套 `retry` 对象：`max_retries`（0..10，默认 0）、`initial_seconds`（1..3600，默认 60）、`max_seconds`（1..86400，默认 900 且不小于首次等待）、`on_timeout`（默认 false）。只有用户明确要求时开启；重试会在新会话重新执行原任务，可能重复发信/写入/产生费用。
- 状态：`schedule_update` 可设置 `enabled`/`paused`/`cancelled`；取消须单独提交 `status=cancelled`，运行中返回 `cancellation_requested=true` 表示仍在等待实际退出。

## 结果字段

- 通用：`ok`、`operation`、`error`（含 `code`/`message`/`repair_action`）。
- `schedule_list`：`tasks`、`total`、`active`。
- `schedule_get`/`schedule_create`/`schedule_update`：`task`（含 `recent_runs` 时按 `history_limit`）。
- 任务结果统一带 `next_run_at`、`status`、`last_run`、`last_error`；创建/更新回执只表示保存成功，不等于已经执行。
- `schedule_history`：`task_id`、`runs`、`occurrences`。
- `schedule_delete`：`task_id`、`deleted`。
- 更新启用重试时返回 `warning`，提示重试可能重复产生副作用。
