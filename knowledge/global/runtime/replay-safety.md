# 重放决策表与副作用安全边界

本文逐行说明框架内所有可能重放或重新推理的路径，回答三个彼此独立的问题：本次操作是否可能已经提交（或响应已开始流出）、有没有幂等保证、当前是否会自动重放。

`replay_safe`（操作是否允许重放）、`response_started`（响应是否已开始流出）、`interrupted_unknown`（本次执行结果是否已知）不是同一维度：操作允许重放不代表结果已知，结果未知也不代表操作一定允许重放。Provider 请求重试、工具副作用去重和任务恢复各自使用独立事实判断，不应合并成一套状态机。

## 决策表

| 路径 | 是否可能已提交 | 幂等保证 | 当前是否自动重放 | 重放后果 | 依据 |
|---|---|---|---|---|---|
| Provider 请求：无输出且未收到终态（传输重放） | 可能；上游可能已受理、生成或计费，但客户端未收到输出或终态 | Kemo 网关按 `request_id` 幂等（`Idempotency-Key` 与 `X-Request-ID` 同值），传输重放复用相同正文和 ID；Chat 无服务端幂等 | 是；瞬时错误且预算未耗尽。Kemo 传输层最多 6 次尝试，外层 `RetryManager` 最多 6 次，内层耗尽后外层不放大 | Kemo 返回同一响应；Chat 可能重复推理计费。工具只在接受完整有效响应后执行，已成功工具不重跑 | `run/conversation/provider_exchange.py:121`、`:214-239`；`provider/adapters/gateway.py:492-501`、`:600-604`；`provider/adapters/reliability.py:64-76`、`:112-130`；`provider/retry.py:70` |
| Provider 请求：已有失败终态或已输出部分文本/思考（新 `request_id` 重新推理） | 已提交；已收到失败终态，或部分输出已流出 | 使用新 `request_id`、`parent_request_id` 和递增 `attempt`，对同一输入快照重新推理；不是传输重放 | 是；瞬时错误且未产出媒体。已产出媒体（`media_emitted`）时拒绝重放 | 可能重复推理计费；部分输出先封存为不完整 RAW 快照，不重复拼接；工具与整合保持原现场 | `run/conversation/provider_exchange.py:166-188`、`:214-239`、`:233-252`；`run/conversation/runtime_helpers.py:514-534`；`run/conversation/main_orchestration.py:1146`、`:1219-1232` |
| 流式 SSE 续传（`Last-Event-ID`） | 可能；服务端已生成部分或全部响应 | 复用同一 `request_id` 和请求正文，携带最后完整事件的 `Last-Event-ID`；强制同一 `response_id`；`StreamSequenceGuard` 丢弃重复事件 ID/sequence | 是；仅 Kemo 传输层，最多 6 次尝试，等待可取消 | 续接同一响应，不重复展示文本或工具调用；续传返回不同 `response_id` 时明确失败，不拼接 | `provider/adapters/gateway.py:453-613`（关键 `:464-480`、`:492-501`、`:545-573`、`:600-604`）；`provider/adapters/reliability.py:64-149` |
| 工具执行：`AttemptToolDedup` 的 `block` 类 | 是；副作用工具可能已真实执行，成功后按签名记录 | 框架按 `(name, arguments)` 签名去重；同一尝试、Provider 故障恢复后的重试、子代理 run 重试都拦截；跨尝试恢复保留签名；不依赖工具自身幂等 | 否；返回 `duplicate_blocked`，不执行、不复用旧结果；失败副作用在 Provider 恢复时也保留保护 | 不会重复副作用；模型收到拒绝回执后需调整步骤或查询最新状态 | `run/retry/tool_dedup.py:10-49`、`:52-60`、`:63-152`；`run/conversation/runtime_helpers.py:45-89`、`:403-454`；`run/conversation/main_orchestration.py:529-571`；`run/agents/model_loop.py:560-588`；`run/agents/retry_policy.py:57-95` |
| 工具执行：`AttemptToolDedup` 的 `reexecute` 类（只读查询与 `expand_call`） | 只读查询通常无副作用；`expand_call` 所有命令（含外部写、发消息、同步、删除等）可能有副作用 | 框架不缓存、不拦截；只读查询按当前状态重新执行；`expand_call` 依赖模块自身的幂等、权限和确认合同 | 是；每次调用都真实执行，仅受 `tools.consecutive_identical_call_limit` 连续相同调用上限约束 | 查询获得最新结果；`expand_call` 的副作用命令在重复调用或 Provider 恢复后会再次执行，框架层没有签名幂等保护 | `run/retry/tool_dedup.py:10-60`（`expand_call` 在 `:53-54` 恒为 `reexecute`）；`tests/core/test_runtime_features.py:3407-3468`；`knowledge/global/runtime/provider-reliability.md:108` |
| 任务恢复：主对话 `recover_interrupted` / `interrupted_unknown` | 可能；宿主退出时 live 工具可能已执行或部分执行，状态未知 | 恢复本身不重放；标记 `interrupted_unknown`、保留 `execution_live=1`、写 `replay_permitted=False` 和 `tools_detached=True`；追加 `owner_lost` 回执并退休旧 tool_call/tool_result VIEW；新整合不继承旧整合的签名去重 | 否；恢复不重放。后续新整合若模型再次发出同签名调用，框架不会自动拦截，只依赖 `owner_lost` 提示先核对 | 副作用状态未知，需要用户或模型先核对；若忽略提示重复调用，可能重复副作用（见下节 5 条实测） | `run/cards/execution.py:50-62`、`:126-155`、`:168-241`；`run/cards/store.py:347-359`；`run/conversation/runtime_helpers.py:219-248`；`run/conversation/main_orchestration.py:315-316` |
| 子代理续跑恢复（`card_stream` 的 `interrupted_unknown` / `legacy_execution_unknown`） | 可能；续跑快照里存在 live 或旧未知工具 | 恢复时把 `interrupted_unknown` 签名加入 `_legacy_unknown`；模型再次请求同签名返回 `legacy_execution_unknown` / `duplicate_blocked`，不执行 | 否 | 不重复执行；模型被告知先核对实际状态 | `run/agents/card_stream.py:164`、`:205-211`、`:460-461`、`:544-552`；`run/agents/model_loop.py:565-570` |
| Cron 重跑（`AttemptOutcome.can_retry`） | 可能；上一 attempt 可能已执行工具、发信或写入；重试在新会话执行原任务 | 仅拦截未确认状态：`unconfirmed`、`cancelled`、`send_unconfirmed`、`stop_exit_unconfirmed` 不重试；`timed_out` 需 `retry_on_timeout` 且 `should_retry_new_run`；整任务重跑不继承上次工具签名，幂等由任务或技能自行维护 | 是；`failed` 且 `should_retry_new_run`，或满足条件的 `timed_out`，受 `retry_max_retries` 约束；使用新会话和新 attempt | 未确认投递保持暂停或失败，不补发；已成功步骤的副作用在整任务重跑时可能重复 | `cron/attempt.py:14-35`、`:81-86`、`:108-141`；`cron/executor.py:145-193`、`:231-243`、`:298-318`；`knowledge/global/runtime/task-automation.md:138`；`plugins/task_time/SKILL.md:75` |
| 子代理 run 级重试（`run_attempts` + `RetryLedger`） | 可能；失败尝试内可能已执行工具 | `_AgentRetryState.recovery` 跨尝试保留 `block` 类工具签名与结果，重试时同签名返回 `duplicate_blocked` / `recovery_blocked`，不返回旧结果；`reexecute` 查询重新执行；记录上限 32 次或 120,000 字符，超出后不再记录 | 是；可重试错误触发整次 run 重试，最多 6 次尝试；已记录的成功副作用由签名保护拦截 | 已记录副作用不重复执行；超出记录上限的 `block` 类调用在重试时可能失去保护；查询重新执行 | `run/agents/runner.py:63-150`；`run/retry/loop.py:21-92`；`run/agents/retry_policy.py:68-175`；`run/agents/model_loop.py:203`、`:560-607` |
| 上下文容量恢复（`context_recovery`） | 可能；原请求可能已被上游处理或已输出部分内容 | 不重新执行工具；已有部分输出先存不完整 RAW 快照；压缩上下文后重试，最多 3 次；不裁掉 RAW | 是；只重试 Provider 请求，不是工具重放 | 可能重复推理计费；已执行工具不重跑 | `run/conversation/main_orchestration.py:979-981`、`:1073-1093`；`knowledge/global/runtime/provider-reliability.md:61-63` |
| 摘要/压缩 Provider 请求（`RetryManager.call`，`replay_safe=True`） | 可能；摘要推理可能已计费，轮询 GET 可能已返回 | 请求 `tool_choice={"mode":"none"}`，工具调用被拒绝执行；网络重试复用正文和 ID；结构化拒绝换新 `request_id`；轮询 GET 天然幂等 | 是；`replay_safe=True`，受 deadline、次数和取消约束 | 可能重复推理计费；没有外部工具副作用 | `run/cards/summarize.py:327-339`、`:361-381`、`:433-437`、`:489-494`；`provider/retry.py:56-82` |

### 结论：哪些路径可能重复副作用且没有幂等保护

- 框架在自动重试和恢复链路中，对已声明为副作用的 `block` 类工具（`file` 写、`shell` run、`external_message`、`network` 写、`memory_manage` 写、任务/计划变更、`multimodal` 生成等）不会重复执行；成功签名在 Provider 重试、子代理 run 重试和续跑恢复中均被拦截（子代理受 32 条 / 120,000 字符记录上限约束）。
- 存在三类框架层未提供幂等保证、可能重复副作用的路径：
  1. `expand_call` 的 `reexecute` 声明覆盖所有命令，包括可能产生外部副作用的命令；框架不按签名拦截，依赖模块自身的幂等、权限和确认合同（文档已声明）。
  2. Cron 整任务重试在新会话重新执行原任务；只拦截未确认、取消和未确认投递，已成功步骤的副作用可能随重跑再次发生（文档已要求任务或技能自行维护幂等）。
  3. 主对话进程中断恢复后，新整合不继承旧整合的 `AttemptToolDedup` 签名；`owner_lost` 提示要求先核对，但框架不会阻止模型再次发出同参数高风险调用。子代理 `card_stream` 续跑则有 `_legacy_unknown` 拦截，两者行为不对称。
- Provider 请求层（含新 `request_id` 重新推理、摘要请求和 `context_recovery`）可能重复推理计费，但不执行工具，不属于外部副作用；已产出媒体时不再自动重放。

## 5 条 `interrupted_unknown` 实测核对

只读查询对象为 `D:\kemo-agent\users\kesepain\history\cards.sqlite3`（`mode=ro`）。运行数据的实际路径是 `history/cards.sqlite3`，不是 `runtime/cards.sqlite3`。查询时状态分布包含 `interrupted_unknown 5`、`running 1`、`completed 60143`、`failed 5063`、`duplicate_blocked 417`、`timed_out 154`、`handed_off 115`、`identical_call_blocked 18`、`cancelled 14`、`invalid_arguments 3`、`not_executed 2`。背景材料中较早时刻的 `running 3` 属于正常在途任务，数据会随运行变化。

5 条记录均为 `shell`，恢复记录均为 `reason=owner_lost`、`replay_permitted=False`、`tools_detached=True`、`unknown_executions=1`；执行行均为 `status=interrupted_unknown`、`execution_live=1`、`finished_at=None`。`original_call` 由 `json_text` 以 `sort_keys=True` 持久化（`run/cards/models.py:15-18`），因此文本相等等价于同名称同参数。

| execution_id | 调用 | started_at | 同 `tool_call_id` 后续 | 同 `original_call` 后续 | 全库同 command 后续 | 恢复后会话走向 |
|---|---|---|---|---|---|---|
| `exec_39e265391d3a452fac62c9cdeaac0956` | `shell`（终止进程命令） | 2026-11-10T15:52:34Z | 0 | 0 | 0 | 该会话无后续整合 |
| `exec_3526fe1f2fb9427d9274706473f9edec` | `shell`（只读统计命令） | 2026-11-12T14:44:58Z | 0 | 0 | 0 | 该会话无后续整合 |
| `exec_b065363f458e42bfaed9d193800968bf` | `shell`（启动 wrangler dev） | 2026-11-14T02:03:52Z | 0 | 0 | 0 | 后续整合中模型先检查进程和日志，之后以不同参数重启 `wrangler dev` |
| `exec_9f6707604ece4b8c82f85aafdf4b18f2` | `shell run`（运行检查脚本） | 2026-12-06T14:00:48Z | 0 | 0 | 0 | 后续整合中模型改用 `--resume-final`、`--orbit-clamp-final` 和 URL 参数运行同一脚本 |
| `exec_566d7013294a486ca3bb3b74b9945677` | `shell run`（VS InstallCleanup） | 2026-12-08T04:21:21Z | 0 | 0 | 0 | 后续整合中模型先检查进程、日志和目录状态，再以新脚本重新发起清理，并继续清理残留目录 |

核对结论：

- 5 条均没有同 `tool_call_id` 的后续执行行，没有同 `original_call` 的后续执行行，全库也没有完全相同 command 的后续执行行；未发现框架自动重放。
- 5 条恢复都写入了 `owner_lost` 回执，其中 4 条在查询时仍位于有效 VIEW，1 条因会话后续活动已退出有效 VIEW；原 `tool_call` 与 `running_notice` 均退休出 VIEW。`owner_lost` 回执保留 `original_call` 并提示“宿主已退出；副作用与隔离执行状态未知，不自动重放”。
- 2 个会话恢复后没有后续整合；3 个会话中模型在核对状态后，以不同参数或新脚本再次发起同类动作。这是模型核对后的新调用，不是框架自动重放；它也说明恢复提示确实进入了上下文。
- 这与顾问的纠正一致：`interrupted_unknown` 只说明本次执行结果未知，不能证明布尔 `replay_safe` 已导致错误重放。5 条真实案例中恢复行为是保守的。

## 接口审查：`replay_safe` 布尔是否足够

- `RetryManager.call` 的调用点只有 `run/cards/summarize.py:376` 和 `:491`，两者都是摘要或轮询请求：轮询是只读 GET，摘要是 `tool_choice={"mode":"none"}` 且工具调用会在执行前被拒绝。两者都没有外部工具副作用，`replay_safe=True` 准确。
- `RetryManager.call` 的 `replay_safe` 是必填关键字参数（`provider/retry.py:56-58`），未声明时直接抛出 `TypeError`，不存在默认获得重放资格。未声明工具和动作在 `attempt_dedup_policy` 中默认返回 `block`（`run/retry/tool_dedup.py:52-60`）。
- `provider_exchange.exchange` 不使用 `RetryManager.call`。它已用独立事实判断：`terminal`（是否收到终态）、`partial`（是否已流出文本或思考）、`media_emitted`（是否已发布媒体）、`captured` 和 `stream_usage`。`new_inference = terminal is not None or partial`（`run/conversation/provider_exchange.py:233`）：无输出且未收到终态时复用同一 `request_id` 传输重放，已有终态或部分输出时换新 `request_id`，已发布媒体时不重试（`:216`）。这些事实足以表达当前全部实际决策，三态枚举不会改变任何现有分支，只会增加未使用状态。
- 结论：现有布尔加独立事实已能保守表达全部实际决策，**已证明不需要改接口**；本次只补回归测试。
- 注意：`provider_exchange` 的 `retrying` 事件 metadata 中 `"replay_safe": not new_inference`（`run/conversation/provider_exchange.py:244`）表示“传输层是否复用同一 `request_id` 和正文”，与 `RetryManager.call(replay_safe=...)` 的“操作是否允许重试”同名不同义，不要合并。
- `run/retry/__init__.py:1-14` 已修正为准确描述：`run_attempts` / `RetryLedger` 只用于子代理（`run/agents/runner.py:144`），主对话共享分类函数并使用自己的 Provider 请求级循环。`run/retry/policy.py:307-341` 的 `retrying_event` 在生产代码中没有调用者，仅测试使用；本次不删除导出。

## 回归测试

- `tests/cards/test_retry.py`：未声明 `replay_safe` 不获重放资格；显式 `replay_safe=False` 不重试；瞬时失败在 `replay_safe=True` 下可重试。
- `tests/core/test_tool_dedup_policy.py`：未声明工具或动作默认 `block`；只读动作仍 `reexecute`；重复副作用拦截、Provider 恢复后查询刷新和副作用去重。
- `tests/cards/test_execution_failures.py`：进程中断恢复把未知高风险 `shell` 标记为 `interrupted_unknown`，写 `owner_lost` 回执且不自动重放。
- `tests/cron/test_cron_retry.py`：`AttemptOutcome.can_retry` 对 `unconfirmed`、`cancelled`、`send_unconfirmed`、`stop_exit_unconfirmed`、`timed_out` 和普通失败的分支。
- `tests/cards/test_runtime.py`：无输出传输重放复用同一请求；部分输出后换新 `request_id` 重新推理；已发布媒体不自动重试。
- `tests/core/test_preview_runtime_safety.py`：主对话与子代理共用去重策略，只读查询重跑、副作用拦截。
