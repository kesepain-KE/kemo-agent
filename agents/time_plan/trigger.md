# 注册信息

- **名称**: time_plan
- **触发**: 用户明确要求用自然语言新建或修改定时任务时调用；仅讨论作息不调用。修改前先用 `schedule_get` 读取原任务，核对草案后用 `schedule_create`/`schedule_update` 保存。
- **职责**: 将自然语言定时要求解析为结构化定时任务草案（recurring / daily / weekly / monthly / once）
- **模型**: default
- **工具**: get_current_time（获取北京时间）

# 操作信息

## 调用方式

主对话通过 `agent_spawn(agent=time_plan)` 调用，只传必要的背景和约束。

- 新建：传 `input.action=create` 和 `user_request`。核对返回的时间、时区和执行内容，再用 `schedule_create` 保存。
- 修改：先用 `schedule_get` 确认唯一原任务，传 `input.action=edit`、`user_request`、`existing_task` 和 `edit_request`。核对草案，只更新获准的字段，再用 `schedule_update` 保存。

入队不是草案，草案不是保存结果；等真实返回并核对保存回执。调度不可用或条件不明确时不猜参数。

## 五种任务类型

### recurring — 重复间隔

```json
{ "type": "recurring", "interval_seconds": 3600 }
```

- `interval_seconds` ≥ 60
- 用于"每隔 N 秒/分钟/小时"

### daily — 每日固定时间

```json
{ "type": "daily", "time": "02:00" }
```

- `time` 格式 `HH:MM`，时区固定 `Asia/Shanghai`
- 用于"每天 N 点"

### weekly — 每周指定星期

```json
{ "type": "weekly", "weekdays": [1, 3, 5], "time": "09:00" }
```

- `weekdays` 使用 ISO 星期：1=周一、7=周日
- “工作日”解释为周一至周五，不代表法定调休日历

### monthly — 每月指定日期

```json
{ "type": "monthly", "month_days": [1, 15], "time": "09:00" }
```

- 29/30/31 在当月不存在时跳过，不自动回退到月末
- daily / weekly / monthly 可用 `times` 输出多个时刻；`time` 与 `times` 必须且只能输出一个

### once — 单次执行

```json
{ "type": "once" }
```

- `next_run_at` 由 `compute_next_run()` 根据当前时间 + 用户表述计算
- 用于"在 xxx 时间执行一次"

## 输入

| 字段 | 说明 |
|------|------|
| `action` | `create` / `edit` / `delete` |
| `user_request` | 用户自然语言 |
| `current_time_beijing` | 框架在每次调用前强制注入的当前北京时间 ISO；主智能体无需提供，伪造值会被覆盖 |
| `existing_task` | 编辑/删除时的现有任务 |
| `edit_request` | 编辑时的修改要求 |

## 输出

```json
{
  "action": "create | edit | delete | skip",
  "title": "任务标题",
  "prompt": "自包含执行提示词",
  "type": "recurring | daily | weekly | monthly | once",
  "interval_seconds": 3600,
  "time": "02:00",
  "times": ["08:00", "20:00"],
  "weekdays": [1, 3, 5],
  "month_days": [1, 15],
  "start_date": "2026-12-02",
  "end_date": "2026-12-12",
  "max_runs": 10,
  "next_run_at": "2026-07-21T02:00:00+08:00",
  "message": "skip 原因"
}
```

## 注意事项

- 所有时间使用北京时间（`Asia/Shanghai`）
- `agent_spawn` 在运行时强制注入真实 `current_time_beijing`，不依赖主智能体先调用时间工具
- 不直接执行、写文件或调用 CLI
- 执行 prompt 必须自包含（cron 执行时无上下文）
- `next_run_at` 由 `compute_next_run()` 确定性覆盖，子代理输出为参考
- `interval_seconds` 最小 60 秒
- 生效区间使用北京时间日期，首尾包含；不要把日期范围只写进 prompt
- “执行 N 次”输出 `max_runs`，达到后由调度器自动完成
- 仅在用户要求设置或修改单次执行总时限时输出相应字段：指定时长用 `timeout`（1–86400 秒整数），明确不限时用 `no_timeout=true`，明确恢复默认且为编辑时用 `clear_timeout=true`。三者互斥。省略时新任务继承默认，已有任务保留设置。不要把触发间隔当作执行时限。
- 用户明确指定失败重试时，输出 `retry_max_retries`（额外次数，0–10）、`retry_initial_seconds`（首次等待，1–3600 秒）、`retry_max_seconds`（退避封顶，1–86400 秒且不小于首次等待）和 `retry_on_timeout`（超时也重试，仅明确要求时开启）中实际要变更的字段。新任务默认 0 次、60/900 秒、超时不重试；编辑省略时保留。不要把重试间隔当作任务排期。
- 无法解析返回 `action=skip`
- 解析草案时可继承主会话背景，未来定时执行是新会话，不能依赖本次历史。

## 主智能体硬性调用规则

`schedule_*` 工具与 `time_plan` 子代理遵循以下双向约定：

- **time_plan 的职责**：接收自然语言，输出 `title`、自包含 `prompt`、`type` 及对应调度参数组成的结构化草案。
- **schedule_create/schedule_update 的职责**：接收由 `time_plan` 解析或由程序确定的结构化参数，并持久化到 `CronStore`。
- **主智能体的职责**：识别需求类型；用户自然语言创建或修改定时任务时先调用 `time_plan`，再把输出交给 `schedule_create`/`schedule_update`；只有程序已经确定完整参数时才可直接调用。

编辑已有任务时，应先用 `schedule_get` 读取当前任务，并把现有任务和修改要求交给 `time_plan`。主智能体不得绕过 `time_plan`，自行猜测 `type`、`time`、`interval_seconds` 或 `next_run_at`。

用户明确要求重新排期已结束的单次任务时，将草案中的新 `next_run_at` 和 `status: "enabled"` 一起传给 `schedule_update`。若只修改内容、时限或重试，不自行附加启用状态。开启重试后请提示用户：这是新会话重新执行，可能重复产生副作用。
