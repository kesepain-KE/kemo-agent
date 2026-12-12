# task_time

管理北京时间 cron 定时任务，支持创建、列出、查询、执行历史、修改和删除。任务使用扁平 schema。

## 使用原则

### 硬性规则：自然语言定时需求必须先走 time_plan

`task_time` 和 `time_plan` 子代理是搭档：

- `time_plan`：把“每天早上 9 点”“每隔 30 分钟”等自然语言解析为结构化草案。
- `task_time`：把经过解析或由程序确定的结构化参数持久化到 `CronStore`。

| 场景 | 正确路径 | 禁止 |
|---|---|---|
| 用户用自然语言创建定时任务 | `subagent_dispatch call time_plan` → `task_time create` | 直接猜测 `type`、`time`、`interval_seconds` 或 `next_run_at` |
| 用户用自然语言修改已有任务 | `task_time get` → `subagent_dispatch call time_plan (edit)` → `task_time update` | 主智能体自行计算新时间 |
| 删除已有任务 | `task_time get` → 确认目标 → `task_time delete` | 未核对任务便删除 |
| 内部程序已经确定完整参数 | 直接调用 `task_time create/update` | — |

`time_plan` 生成的 `prompt` 必须自包含，因为 cron 执行时没有创建任务时的对话上下文。

### 完整管道

```text
用户自然语言定时需求
  → 主智能体识别定时意图
  → subagent_dispatch call time_plan
  → 得到 title、prompt、type 和对应调度字段
  → task_time create/update
```

## 任务类型

| 类型 | 说明 | 关键字段 |
|---|---|---|
| `daily` | 每日固定时间执行 | `time`：北京时间 `HH:MM` |
| `weekly` | 每周指定星期执行 | `weekdays` + `time` / `times` |
| `monthly` | 每月指定日期执行 | `month_days` + `time` / `times` |
| `once` | 单次执行 | `next_run_at`：北京时间 ISO 8601 |
| `recurring` | 固定间隔重复执行 | `interval_seconds`：至少 60 秒 |

`daily` / `weekly` / `monthly` 可用 `times` 设置每日多个时刻；所有重复任务都可用 `start_date`、`end_date` 设置首尾包含的北京时间生效日期，并用 `max_runs` 限制成功执行次数。

## 单次执行超时

- `timeout`：1–86400 秒的整数；创建或更新时显式设置任务级总时限。
- `no_timeout=true`：取消 Cron 总执行时限，不能与 `timeout` 同时传。
- 新建时不指定：继承 `agent_runtime.default_timeout`（全局初始值 1800 秒）。更新时不指定：保留当前设置。
- 更新时 `clear_timeout=true`：恢复继承，不与 `timeout` 或 `no_timeout=true` 同传。
- 超时发送取消信号，不保证不合作的工具或子代理立即退出；它们仍有自己的预算。
- 已确认退出且未配置超时重试时，超时后记录 `timed_out` 和 `last_stop_reason=timeout`。周期任务需显式重新启用；单次任务还需提供新的 `next_run_at`。
- 自然语言重新排期已超时的单次任务时，将 `time_plan` 输出的新 `next_run_at` 和 `status: "enabled"` 一起提交。重新启用保留 `last_stop_reason` 作为上次停止原因，不代表当前状态。

## 任务状态

| 状态 | 说明 |
|---|---|
| `enabled` | 已启用，等待 cron 调度 |
| `paused` | 已暂停 |
| `running` | 正在执行，由 cron 管理 |
| `retry_wait` | 当前触发等待自动重试 |
| `failed` | 最近执行失败，由 cron 管理 |
| `timed_out` | 触发单次执行时限后退出，由 cron 管理 |
| `completed` | 单次任务已完成，由 cron 管理 |
| `cancelled` | 已取消，不再重试 |

通过 `update` 可以启用、暂停或取消。取消须单独提交 `status=cancelled`，运行中返回 `cancellation_requested=true` 时仍在等待实际退出。

## 失败重试

- `retry_max_retries`：额外执行次数，0–10，默认 0。只有用户明确要求时开启。
- `retry_initial_seconds` / `retry_max_seconds`：指数退避的首次等待和封顶，默认 60 / 900 秒，范围分别为 1–3600 / 1–86400 秒；后者不得小于前者。
- `retry_on_timeout`：任务超时且确认退出后可重试，默认关闭。未提交的配置保留原值。
- 重试在新会话中执行原任务，可能重复发信、写入或产生费用。上次投递未确认时先核对，不自动补发；需要断点续跑和幂等去重的任务由技能或业务自己维护。
- `retry_wait` 可暂停、取消或删除；修改重试策略或排期会结束旧重试链。未到期不能手动跳过等待。

## 返回字段

| 字段 | 适用 action | 说明 |
|---|---|---|
| `ok` | 全部 | 操作是否成功 |
| `tasks` | `list` | 过滤后的任务数组 |
| `total` | `list` | 过滤后的任务数量 |
| `active` | `list` | 过滤结果中状态为 `enabled`、`running` 或 `retry_wait` 的任务数量 |
| `task` | `get` / `create` / `update` | 单个任务详情 |
| `occurrences` | `history` | 按一次计划触发分组的执行记录，组内按尝试次数排序 |
| `task_id`、`deleted` | `delete` | 删除结果 |
| `error` | 全部 | `ok=false` 时的失败原因 |
