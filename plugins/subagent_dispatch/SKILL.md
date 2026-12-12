# subagent_dispatch
发现并调用当前用户可用的公开子代理；支持预算披露、立即回执、预算停止后续跑、运行中指导、显式拆分、状态查询和取消。

## 创建子代理四步流程（必须遵守）

收到创建子代理的请求后，不得立即调用 `action=create`。必须依次完成以下四步；
只要仍有关键配置未经用户确认，就暂停创建并继续沟通。

### 第一步：批判性判断

先判断需求是否真的需要一个独立子代理。

适合创建子代理的场景：

- 任务需要独立的 LLM 推理、独立 prompt 或独立工具调用循环。
- 能力需要被定时任务、主智能体或多个入口反复复用。
- 任务需要与主对话隔离上下文、模型档位或权限边界。

不适合创建子代理的场景：

- 单次查询、一次性整理或纯文件增删改。
- 用户只是询问问题，主智能体可以直接回答或执行。
- 一个现有插件、技能或已注册子代理已经覆盖需求。

子代理是有独立提示词、权限和运行成本的重型能力。如果没有稳定复用价值，明确说明
不建议创建的原因，并给出直接执行、插件或技能等更简单的替代方案。

### 第二步：确认工具权限

确认确实需要子代理后，必须向用户确认以下权限：

1. 需要开放哪些插件工具。
2. 需要开放哪些共享技能。
3. 是否访问全局知识库或共享知识库。
4. 是否继承主对话历史。

应从主智能体当前 Tool Registry、已注册插件和共享技能清单中列出真实可用名称供用户选择。
`subagent_dispatch action=list` 只列出公开子代理，不能用来获取工具列表。

不要替用户扩大权限。用户选择“不开放”或明确接受默认值时，使用空工具、空技能白名单，
关闭知识库访问和历史继承；未确认时不得把“默认最小权限”视为已经获得用户同意。

### 第三步：确认触发提示词

询问用户：“主智能体在什么情况下应该调用这个子代理？”

- 引导用户用自然语言描述明确的触发条件，例如“当用户要求搜索并对比多个来源时”。
- 将用户描述精炼为一至两句话的 `trigger_condition`，并回显给用户确认。
- 不得直接使用“当任务符合描述且需要独立处理时”这类默认文本，除非用户明确表示无所谓。
- 同时确认写入 `AGENT.md` 的 instruction 能清楚描述职责、输入、输出和禁止事项。

### 第四步：检查冲突与创建

调用 `action=create` 前必须完成：

1. 调用 `action=list`，检查拟用名称是否与当前可见子代理冲突。
2. 检查名称符合 `^[A-Za-z][A-Za-z0-9_-]{0,63}$`。
3. 汇总并让用户最终确认：名称、描述、instruction、工具与技能白名单、知识权限、
   历史继承设置、触发条件。
4. 用户明确确认后，调用 `action=create` 并传入完整 `definition`；名称冲突仍以创建接口的
   原子校验结果为准，不能绕过隐藏或内置名称保护。
5. 创建成功后报告名称、路径、触发条件和实际授权；创建失败时报告原始校验错误，不得
   偷偷改名或放宽权限后重试。

### 子代理目录不是固定模板

`action=create` 只建立安全的数据型最小包，不代表子代理只能包含生成的合同文件。创建成功后，可以使用正常文件或代码工具在 `users/<user>/agents/<name>/` 内自由增加任意模块、目录、资源、Schema 或完整工程；复杂逻辑可由可选的根 `executor.py` 作为薄适配入口导入。额外文件不会仅因存在而自动注入或执行，也不得因模板未列出而被删除或强行合并。

自定义执行器会被主进程直接导入，没有代码沙箱。只有在确实需要可信自定义代码时才添加，并重新发现校验、测试取消与超时；简单 LLM 子代理可以保留创建器生成的最小包，不必为了匹配模板增加执行器或内部目录。

## 调用已有子代理

- `list`：列出当前用户可由主智能体调用的公开子代理，含有效默认工具额度
  max_iterations、default_timeout、supports_budget_override、supports_resume、
  authorized_plugins（当前授权交集，不是声明的 *）和 knowledge_scopes。
- `call` 在提交前复用代理 input_schema 校验；不合法返回 `ok=false/status=invalid_input`，
  error 只含 missing/unknown/allowed/required 字段名与简短提示，整个回执最多400字符，
  不自动补齐或改字段别名。该错误不入队、不建任务、不占子代理额度、不进入完成屏障，
  仍是一次工具失败。过长列表会标记 truncated，需要完整契约时用 list。
  取不到 schema 或读取异常时跳过前置校验，外部代理保持原调用链；runner 校验仍保留。
  runner 输入错误的 schema_hint 只带字段提示，与message合计最多600字符。
- `call/resume` 的 `max_tool_calls` 是本段工具额度：省略使用默认（resume 沿用上一段），
  正整数覆盖默认，0 显式不限工具次数。仅公开的本地 LLM 非串行业务代理可覆盖，
  不改变插件/技能/知识权限；取消、单次工具时限、重复调用和连续失败保护继续生效。
  调整前先评估任务范围，广泛审计优先按可独立交付阶段拆分，不默认使用不限次数。
- 工具额度耗尽时状态为 `tool_limit`，stop_reason 为 `tool_budget_exhausted`；
  已退出、有有效快照且 resumable=true 才能 resume。每段获得新额度，
  例如 80 次停止后再 resume 可再调用 80 次，budget 同时保存本段和累计数。
  模型内部重试不重置本段工具预算；结论收尾不再开放业务工具，也不保证成功。
  旧版 failed + AgentToolLimitError 会提示 resume_candidate；允许显式申请续跑，
  但仍须有匹配定义/轮次/身份的有效私有安全点，不能恢复任意失败或从头补跑。
- Provider 响应以 `output_truncated` 结束时，按累计 Provider 重试额度自动重试，最多额外5次
  （含首次共6次尝试）；保留请求前上下文和已完成调用，不接受截断内容，也不执行该响应中的工具调用。
  若任务已实际退出且匹配的安全快照有效，status 会标记 `resumable=true`；主智能体可显式
  resume，从该请求之前的安全点继续，并保留之前已完成的工具结果。旧版记录可直接尝试显式
  resume，框架会重新校验实际终态和快照；其他失败不因此获得恢复权。
- `guide`：task_id + guidance，向当前主任务所属的排队/运行中本地业务子代理
  投递指导，在下一请求安全点处理；不是实时打断在途工具，不启动第二个执行器。
- `split`：task_id + tasks（1..8 个完整 input），只拆实际已退出的预算停止或失败
  任务的剩余工作；由主智能体明确编写阶段、输入与验收，保留 origin_task_id。
  不自动重派。批量入队可部分成功，按 accepted_count/task_ids 核对，只补交未接受项。
  已运行的后台 Shell 要先按 job_id 查询，不把原任务整个重新执行。
- status 附有界预算、最后阶段、最后工具名和已确认用量，不附参数或整包日志；
  约 80% 时子代理收到收尾提醒，主代理在请求安全点收到每段一次可确认的短预警。
  多个同根任务同类预算停止时附聚合建议，不自动增加费用。
- 工具残留桶达到容量或死锁观察阈值时，`execution_mode="thread"` 且依赖闭包/事件回调等
  不可 pickle 活上下文的调用不会伪装成隔离进程执行，而是返回明确的容量错误；这表示
  当前调用未启动，不应自动重试或把它报告为子代理业务失败。若工具有可验证 entrypoint，
  shell、external_message 和非只读 file 仍按进程隔离。
- `call` / `resume`：成功入队即返回 `task_id`、`queued/running` 和 `detached: true`；
  `wait=true` 让主对话等提交回执再继续推理；它不让插件同步等待子任务终态。
  回执不是结论，子任务仍是主对话必要依赖。
  多个独立业务任务可直接提交；有依赖时先等框架交付真实结果再提交下一步，无需反复 status 轮询。
  调度并发、失败和取消见 `knowledge/global/runtime/agent-task-coordination.md`。
- `status`：用原 `task_id` 立即查询；加 `wait=true` 可续等终态，`timeout` 为 1～60 秒的整数，默认 30，只约束查询。
  `wait_outcome=finished` 表示已到终态，仍须查看原 `status` 和 `error`；`timeout` 返回最后快照，不取消或重新派发子任务。
  除 `call`、`resume`、`status` 外，其他 action 忽略 `wait`。
- `read_result`：同一对话内可按原 `task_id` 回读已完成、已有持久化结论的公开本地子任务。
  `result_integrity.state=truncated` 时，按 `omissions` 给出的 JSON Pointer 选择所需字段，
  如 `result_pointer=/candidates/80`；省略则读结论根对象。短结果返回 `data`，
  长结果返回 `json_chunk`，沿用同一 Pointer 和 `next_offset` 读至其为 null 后拼接解析。
  不因预览缺项重新派发任务；回读只给脱敏业务结论，不给执行轨迹或私有上下文。
- `resume`：继续同一对话空间内已“超时停止”“工具额度停止”或符合条件的 `output_truncated`
  且可恢复的任务；使用原 task_id，
  可附 guidance 限定剩余工作；旧 timeout 和 wait 不再为这类任务设置总时限或同步等待。
  沿用原任务编号与提交顺序，run_count 增加，每轮重新计时并分配新段额度；不是重新派发相同任务。
  不能恢复仍在停止中的线程、已完成/取消任务、外部代理、自定义 Python 执行器或维护代理。
  同任务不能并发续跑；快照失效、定义变化或权限不再允许时明确拒绝，不从头重做。
- `cancel`：请求中断。以 `cancel_state=requested/still_running/exited` 区分受理、仍在运行和本地确认退出；退出不代表撤销副作用。
- 主智能体默认只接收结论、必要证据、产物路径和未完成事项；call/status/resume
  与终态通知不附工具记录或原始 metadata；心跳仅带有限的安全卡片摘要。工具过程见网页任务详情。
  超时有结论时返回已有结论，无结论时明确说明；不能把执行轨迹冒充已确认结论。
- 调用前先读取目标子代理的 `trigger.md`，按其中约定构造结构化 `input`。
- `task_plan` 同样立即回执；框架补齐规划输入，在发布真实结论前校验并落库。创建计划以落库回执进入审批边界；提交回执不触发审批，不放行同批后续工具。
- `time_plan` 的 `current_time_beijing` 由框架按 `Asia/Shanghai` 强制注入；调用方无需先调时间工具，手工提交的同名值也会被覆盖。
- `self_improve` 由主智能体调用时只允许 `manual_review`；压缩提取和记忆晋升模式属于引擎/调度器私有入口。
- 手动压缩走 `/compress` 对应的 CardStream 请求屏障；滚动摘要由运行时直接请求 Provider，不通过子代理调用。
- `general_worker` 是通用执行助手：明确传入 task、必要背景、约束和验收条件，可用 `wait=false`
  后台执行。插件、技能和知识采用当前用户授权；拓展/感知不自动注入，可通过已有授权工具按需使用。
  `task` 是唯一必填项；`context` 为可选背景字符串，`constraints`、`acceptance_criteria`
  可使用一段文字或字符串数组。范围、问题和交付要求写入 `task` 或 `context`，不另造字段。
  它不能继续委派，也不会自动继承主对话历史。调用前读取其 `trigger.md`。
- 其他公开子代理只获得自身 `agent-config.json` 声明的能力以及调用方显式输入，
  不会仅因主智能体拥有某项工具就自动获得授权；显式 `allow=["*"]` 才选择当前用户已授权的动态工具集。
- 托管本地模型循环不设任务总时限，兼容旧 `timeout` 值；Python 执行器在模型循环之外
  仍有期限，独立维护和直调也保留原保护。单次 Provider、摘要、工具和取消收尾另有时限。
  本地模型循环每满 600 秒在下一个安全点报告一次；被阻塞时不发，不补发，缺心跳不判死。
  心跳只随主 Provider 请求和 Web 短进度发送；不会代替真实结论。

### 调用外部智能体

`action=list` 也会列出当前用户已授权拓展中的外部智能体。外部条目的名称采用
`external:<scope>:<拓展名>:<代理名>`，例如 `external:user:remote_bridge:researcher`。
调用时仍用 `action=call` 提交完整句柄及业务输入。外部调用受拓展权限、路径、传输超时和
结果大小保护；本地退出或传输断开不证明远端退出。不承诺远端心跳或强制停止。

要绑定外部智能体，在对应拓展目录内增加可选的 `agent_bridge.json`：

```json
{
  "schema_version": 1,
  "agents": [
    {
      "name": "researcher",
      "description": "外部研究智能体",
      "command": "external_agent_call",
      "input_schema": {"type": "object", "additionalProperties": true},
      "output_schema": {"type": "object", "additionalProperties": true},
      "timeout": 600
    }
  ]
}
```

拓展的 `start_expand.py` 收到的参数为 `{agent, input, protocol}`，必须返回
`{"status":"completed","data":{...}}`（可选 `usage`、`model`）。远程 URL、访问令牌和其他
凭据只能保存在拓展自己的受信配置或环境变量中，不能写入 `agent_bridge.json`、Prompt、回复或日志。
