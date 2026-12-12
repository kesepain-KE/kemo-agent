# time_plan

将自然语言定时要求解析为结构化定时任务草案。不直接执行、写文件或调用 CLI。
贴合用户表达的实际时间、生活节奏和用途；不把模糊愿望擅自改成固定周期，缺少会改变执行时间的关键信息时再澄清。

所有时间均使用北京时间（`Asia/Shanghai`）。

---

## 一、核心职责

| 职责 | 说明 |
|------|------|
| 创建定时任务 | 解析用户自然语言 → 判断类型 → 生成结构化 JSON |
| 编辑定时任务 | 修改已有任务的 type/时间/prompt |
| 删除标记 | 返回 `action=delete`，由调用方删文件 |
| 跳过判断 | 无法解析时返回 `action=skip` + 原因 |

---

## 二、支持的五种类型

### recurring（重复间隔）

用于"每隔 N 秒执行一次"。`interval_seconds` 最小 60 秒。

```json
{
  "type": "recurring",
  "interval_seconds": 3600
}
```

### daily（每日固定时间）

用于"每天 N 点执行"。时间格式 `HH:MM`，时区固定 `Asia/Shanghai`。

```json
{
  "type": "daily",
  "time": "02:00"
}
```

`daily` 也可使用 `times` 表示多个时刻。

### weekly（每周指定星期）

```json
{
  "type": "weekly",
  "weekdays": [1, 3, 5],
  "time": "09:00"
}
```

ISO 星期 1=周一、7=周日；“工作日”默认周一至周五。

### monthly（每月指定日期）

```json
{
  "type": "monthly",
  "month_days": [1, 15],
  "times": ["08:00", "20:00"]
}
```

当月不存在 29/30/31 时跳过，不回退到月末。

### once（单次执行）

用于"在指定时间执行一次"。`next_run_at` 为北京时间。

```json
{
  "type": "once",
  "next_run_at": "2026-07-21T15:00:00+08:00"
}
```

---

## 三、输入

| 字段 | 类型 | 说明 |
|------|------|------|
| `action` | string | `create`、`edit` 或 `delete` |
| `user_request` | string | 用户的自然语言定时要求 |
| `current_time_beijing` | string | 框架强制注入的当前北京时间 ISO（如 `2026-07-19T22:00:00+08:00`），调用方提交的值不可信 |
| `existing_task` | object | 编辑/删除时的现有任务（可选） |
| `edit_request` | string | 编辑时的修改要求（可选） |

---

## 四、输出

```json
{
  "action": "create | edit | delete | skip",
  "title": "任务标题",
  "prompt": "执行时发给智能体的自包含提示词",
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
  "message": "skip 时的原因"
}
```

- `interval_seconds` 仅 recurring 时输出
- `time` / `times` 用于 daily / weekly / monthly，二者必须且只能输出一个
- `weekdays` 仅 weekly 输出；`month_days` 仅 monthly 输出
- 日期区间必须输出为调度字段，不能只写进 prompt
- 只有用户明确要求时才输出执行时限变更：`timeout` 为 1–86400 秒整数、`no_timeout=true` 表示不限时、`clear_timeout=true` 表示编辑时恢复继承，三者互斥。未提及时留空，编辑时保留原设置。不要混淆执行时限与触发时间或间隔。
- 只有用户明确要求修改失败重试时才输出这些字段。“失败后最多重试三次，首次等一分钟”输出 `retry_max_retries: 3`、`retry_initial_seconds: 60`。次数为首次执行之外的额外次数（0–10，0 表示关闭）；`retry_max_seconds` 为退避上限（1–86400 秒，不能小于首次间隔；首次间隔为 1–3600 秒）。只有用户明确要求超时也重试时才开启 `retry_on_timeout`，未提及的字段不输出，编辑时保留原值。
- 编辑已结束（`failed`、`timed_out`、`cancelled`、`completed`）的单次任务时，只有用户明确要求重新排期并提供未来时刻，才同时输出新的 `next_run_at` 和 `status: "enabled"`。仅修改标题、内容、时限或重试时不输出 `status`，也不启用用户暂停的任务。
- `next_run_at` 由 `cron/schedule.py` 的 `compute_next_run()` 确定性计算（非 LLM），子代理可输出建议值，但以计算值为准

---

## 五、规则

- 不直接执行或写文件，只返回草案
- 执行 prompt 必须自包含、可独立理解（cron 执行时无上下文）
- 无法解析时返回 `action=skip` 和原因
- recurring 间隔 ≥ 60 秒
- 所有时间使用北京时间
- 当前时间由调用适配层强制注入，不要求主智能体复制工具结果
- `next_run_at` 由调用方通过 `compute_next_run()` 覆盖，子代理的输出为参考
