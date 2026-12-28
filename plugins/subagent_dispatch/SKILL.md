# subagent_dispatch

子代理调度工具族。发现并调用当前用户可用的公开子代理；支持预算披露、立即回执、预算停止后续跑、运行中指导、显式拆分、状态查询和取消。子智能体不能创建、调度或管理其他子智能体。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `agent_list` | 列出当前可调用的公开子代理与外部代理，含默认额度、超时、能力与输入契约。 |
| `agent_spawn` | 调用已公开子代理。`agent` 与 `input` 必填；可选 `wait`/`timeout`/`max_tool_calls`。成功入队即返回 `task_id`，不是结论。 |
| `agent_define` | 用完整 `definition` 创建数据型用户子代理包；创建前必须完成权限/触发/冲突确认。 |
| `agent_status` | 用 `task_id` 查询状态；`wait=true` 等待终态，`timeout` 为 1..60 秒查询等待，默认 30。 |
| `agent_result` | 按原 `task_id` 回读已完成结论；结果截断时用 `result_pointer`/`offset` 续读。 |
| `agent_guide` | 向运行中本地业务子代理投递 `guidance`，下一请求安全点生效，不新增权限。 |
| `agent_resume` | 续跑已停止/失败且实际退出的任务；`max_tool_calls` 控制本段额度。 |
| `agent_cancel` | 请求取消任务；是否退出以 `status` 为准。 |
| `agent_split` | 把已停止/失败任务的剩余工作拆成 1..8 个完整 `tasks`；不自动重派。 |

## 创建子代理四步流程（必须遵守）

收到创建子代理请求后，不得立即调用 `agent_define`。必须依次确认：

1. **批判性判断**：只有需要独立 LLM 推理/独立权限/稳定复用才创建；单次查询、简单文件操作或已有能力覆盖时说明不建议创建并给出替代方案。
2. **确认工具权限**：向用户确认插件工具、共享技能、知识库与历史继承；`agent_list` 只列子代理，不用于列工具。未确认前不得把“默认最小权限”当成同意。
3. **确认触发提示词**：把用户描述精炼为 1–2 句 `trigger_condition` 并回显确认；`instruction` 写清职责、输入、输出和禁止事项。
4. **检查冲突与创建**：先 `agent_list` 查重，再汇总名称/描述/指令/权限/触发条件让用户确认，最后 `agent_define` 传入完整 `definition`。失败时报告原始校验错误，不偷偷改名或放宽权限。

## 调用与运行约束

- `agent_spawn` 提交前复用目标 `input_schema` 校验；不合法返回 `ok=false/status=invalid_input` 与字段提示，不入队、不占额度、不进入完成屏障。
- `agent_spawn`/`agent_resume` 成功入队即返回 `task_id`、`queued/running` 与 `detached=true`；`wait=true` 只让主对话等提交回执，不同步等待子任务终态。子任务仍是主对话必要依赖，由框架交付真实结果，无需轮询。
- `max_tool_calls` 是本段工具额度：省略用默认（resume 沿用上一段），正整数覆盖，0 显式不限；不改变插件/技能/知识权限，取消、单次工具时限、重复与连续失败保护继续生效。
- 预算耗尽状态 `tool_limit`，已退出且有有效安全点才能 `agent_resume`；每段获得新额度。Provider `output_truncated` 自动重试保留请求前上下文，不执行截断响应中的工具调用。
- `agent_guide` 不是实时打断在途工具；`agent_split` 只拆剩余工作，保留 `origin_task_id`，批量入队可部分成功，按 `accepted_count/task_ids` 核对。
- `agent_status` 附有界预算、阶段、最后工具名和已确认用量；`wait_outcome=finished` 仍需查看 `status`/`error`，`timeout` 返回最后快照，不取消或重派任务。
- `agent_result` 只回读同一对话空间内已完成且有持久化结论的公开本地子任务；结果完整性截断时按 `omissions` 中的 JSON Pointer 续读。
- `agent_cancel` 是请求中断，不保证立即退出；状态未确认前不重派同一任务。
- 外部代理使用 `external:<scope>:<拓展名>:<代理名>` 句柄；`agent_define` 需要 file 权限，外部代理调用需要 expand_call 权限，由宿主注入所有权与来源，模型不得伪造。

## 结果字段

- 通用：`ok`、`operation`、`error`（含 `code`/`message`/`repair_action`）。
- 提交：`status=queued/running`、`agent`、`task_id`、`detached`、`run_count`、`status_at=submission`、`budget`。
- 查询/回读：`task_id`、`status`/`task_status`、`terminal`、`result_ready`、`process_terminated`、`stop_reason`、`wait_outcome`、`budget`、`result`/`data`、`result_integrity`、`omissions`、`next_offset`；入队回执 `terminal=false` 与最终结果严格区分。
- 取消：`task_id`、`status`、`cancel_requested`、`cancelled`、`cancel_state`。
