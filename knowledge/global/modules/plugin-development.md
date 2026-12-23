# 插件开发与工具运行机制

子代理派发的 call/resume 成功入队即返回回执，旧 wait=true/false 均可用但不等待结果。
提交不解除必要依赖完成屏障；计划审批以真实落库回执为准。

子代理结果与续跑：`subagent_dispatch` 的提交回执只返任务句柄；终态另行交付结论、必要证据、产物和
未完成事项，不回传工具调用轨迹或原始 metadata。工具详情见认证网页。符合条件且已退出的
历史超时、工具额度停止或输出截断任务可显式 resume 同 task_id，
每轮重新计时并分配新段工具额度，累计调用/用量保留；私有快照恢复
已配对协议项而不重放已完成操作；仍活着的工具/线程保留屏障且不可恢复。
外部代理、自定义执行器与串行维护不支持此恢复合同，详见 `knowledge/global/runtime/agent-task-coordination.md`。

本文面向需要创建、修改或排查 `plugins/` 工具插件的开发者。它说明插件如何被发现、
`SKILL.md` 与 `plugin.yaml` 如何分别提供操作说明和机器契约、Provider 工具循环如何执行，以及插件应如何
处理超时、取消、结果大小和权限边界。

Provider 返回工具调用是否完整、Chat/Kemo 两条协议怎样判断可执行终态，另见
`knowledge/global/runtime/provider-reliability.md`。本文从插件注册和运行时执行角度补充该文档。

工具异常返回模型前统一经过 `diagnostic_text()` 脱敏，包含 `api key: value`、`api_key=value`、
Bearer 和 URL 口令；`path` / `url` 诊断字段先移除 query，再脱敏及截断。异常类型、错误码和
重试分类保持不变，结果过大错误仍保留“执行已完成”的事实，不能据此盲目重放副作用。

## 位置与发现

可执行工具只从仓库根目录的直接子目录发现：

```text
plugins/
└── <tool_name>/
    ├── SKILL.md
    ├── plugin.yaml
    └── tool.py
```

发现入口为：

- `plugins/manifest.py::discover_plugin_manifests()`；
- `run/tools/registry.py::discover_tools()`。

运行时只发现同时有 `SKILL.md` 和 `plugin.yaml` 的插件目录；缺任一文件不注册，成对文件中
有无效契约则明确报错。不读取旧的 Markdown 内嵌工具 JSON。共享技能、用户技能、拓展、感知和子代理即使包含
Python 文件，也不能借此注册 Provider function call。

插件的三项名称必须一致：

1. `SKILL.md` 一级标题；
2. 插件目录名；
3. `plugin.yaml` 中的 `name`。

例如目录为 `plugins/example_tool/` 时，标题和工具名都必须是 `example_tool`。任一不一致，
插件发现阶段就会失败，而不是等到调用时再猜测。

机器字段统一放在 `plugin.yaml`，`SKILL.md` 只保留说明。`entrypoint`
必须使用 `file.py:function` 形式，文件位于插件目录内，不得使用绝对路径或 `..` 跳出目录。

## 操作说明与机器契约

两个文件分别维护：

- `SKILL.md` 一级标题后、首个真实二级标题或 `---` 前的发现摘要进入主智能体插件说明，并附作用域和来源路径；其余正文按需读取；
- `plugin.yaml` 提供 Provider 工具 Schema、本地执行入口和插件归属；元数据不作为说明正文注入 Prompt。

说明文本不是可执行代码。机器契约也不会替代操作手册。开发插件时应同时维护两者：
Schema 负责机器可验证的输入边界，说明文本负责使用顺序、授权条件、失败处理和风险提示。

摘要应包含触发场景与关键限制；正文说明前置条件、参数关系、成功证据、副作用和重试边界。仅取时、查看文件元数据或读取获准的文件片段，且 Schema 已说明用法时，可直接调用。其他操作或有疑问先读来源 `SKILL.md`；读取说明本身无需预读。不得根据摘要猜测完整操作或扩大权限。统一编写规范和其他模块的职责划分见 `knowledge/global/engineering/prompt-authoring-standard.md`。

## plugin.yaml 合同

最小内置插件定义：

```yaml
name: example_tool
description: 执行一个受限示例操作。
input_schema:
  type: object
  properties:
    text:
      type: string
  required:
    - text
  additionalProperties: false
version: "1.0.0"
enabled: true
entrypoint: tool.py:run
permission: write
origin: builtin
```

字段含义：

| 字段 | 必填 | 说明 |
|------|------|------|
| `name` | 是 | Provider 工具名；必须等于目录名和一级标题 |
| `description` | 是 | 发给 Provider 的简短工具说明 |
| `input_schema` | 是 | 根节点必须是 object JSON Schema |
| `version` | 是 | 插件自身版本字符串 |
| `enabled` | 是 | `false` 时保留清单但不进入可执行工具集合 |
| `entrypoint` | 是 | 插件目录内的 `file.py:function` |
| `permission` | 否 | `read` / `write` / `delete` / `external`，默认 `write` |
| `origin` | 否 | `builtin`（默认）或 `user`；更新、回滚和打包归属，不发给 Provider |
| `strict` | 否 | Provider 结构化参数严格模式，默认 `false` |
| `timeout_policy` | 否 | `argument_or_default`、`agent_runtime` 或 `submission` |
| `timeout_grace_seconds` | 否 | 显式 `timeout` 的外层看门狗清理宽限，默认 0、范围 0～30 秒；只用于整理正常结果，不得增加业务等待时长 |
| `execution_mode` | 否 | `process`（默认）在独立子进程执行并可在超时后终止；只有必须访问进程内对象的插件才声明 `thread` |

使用现有 PyYAML 安全加载，不定制 YAML 隐式类型。Schema 中的空值类型写成字符串，
例如 `type: [string, "null"]`；裸 `null` 会成为空值并被 JSON Schema 校验拒绝。
可选字段与显式空值语义不同：`task_plan` 的 `tool_name: null` 用于清除既有工具绑定，不能改成仅支持字符串。

### 插件归属与更新

发布包只携带内置插件。用户自建插件在 `plugin.yaml` 声明 `origin: user`；
即使名称与发布插件相同，源码更新、回滚和独立部署也保留整个本机插件目录。
内置插件逐目录比较并更新，退役时删除框架文件，保留配置、凭据和运行数据。
归属损坏时在写入前失败，不将读取错误当作删除许可；没有元数据的本地独有目录也保留。
`plugins/` 根 Python 框架文件和仍被图谱读写工具引用的 `plugins/kemo_graph/` 共用实现随版本更新。

插件内 `config.json`、`config.yaml`、`config.yml`、`.env*`（`.env.example` 除外）、
状态、凭据、数据库、运行锁及 `data/`、`artifacts/`、`logs/` 属于本机数据，不随框架覆盖或回滚，
也不进入发布包。用户插件不进入源码备份；内置插件的程序仍可从备份恢复。

`process` 模式只向子进程传递可序列化的运行上下文，并重新加载清单声明的入口；超时或用户取消会终止整个隔离进程树。普通插件若依赖进程内连接池等不可序列化对象，可显式声明 `thread` 并实现协作取消。`file` 写操作、`shell` 和 `external_message` 的清单入口强制进程隔离，不接受清单线程降级；框架直接注入的内存 callable 仍保留现有执行边界。外部消息由主宿主验证存活注册、用户归属及能力，再将目录 Transport 的发送出口快照交给子进程；只加载 output，不启动 input/轮询/WebSocket，不传整个注册表。没有可隔离出口的自定义内存 Transport 明确拒绝，不能偷偷线程发送。

POSIX 前台 Shell 在建立独立进程组并通知宿主后才执行命令。宿主保留组长的 PID 到清理结束；取消、命令超时和隔离进程异常退出时，即使组长已退出，也清理同组后代。建立进程组失败则不运行命令，不尝试清理未经确认的组。显式后台作业仍走原作业管理路径。
前台外部命令通过取消信号的 `is_set()` 协作停止；POSIX 隔离命令继承宿主负责的进程组，插件只终止和回收直接命令，不等其他组成员关闭输出管道。

### strict 的边界

`strict=true` 只有在整个参数 Schema 都满足目标 Provider 的严格结构化输出子集时才可使用。
这包括所有嵌套 object：它们也必须明确 properties、required 和
`additionalProperties: false`。

含开放对象、自由扩展参数或大量可选字段的普通工具应保持 `strict=false`。网关和客户端不应
偷偷修改插件 Schema 来迎合严格模式。结构化输出工具与普通业务工具是不同场景。

### timeout_policy 的边界

默认策略是 `argument_or_default`：

- 工具 Schema 明确声明 `timeout`，且调用参数提供该字段时，使用调用值；
- 否则使用 `config/global_config.yaml → tools.timeout`，当前默认 240 秒。

`subagent_dispatch` 使用 `submission`：看门狗只保护提交阶段，使用 `tools.timeout`，
不读取模型传入的旧 `timeout` 或 `agent_runtime.default_timeout`。旧插件声明的 `agent_runtime`
策略仍按原独立时限计算。

少数工具会在内部等待期限恰好到达时返回正常的 `timeout` 业务结果。此类工具可以声明很短的
`timeout_grace_seconds`，使框架外层看门狗采用“显式 timeout + 清理宽限”；传入插件的业务参数
和等待上限本身不变。该字段不得超过 30 秒，也不能用于延长实际工作或轮询时间。

内置 `wait_for_condition` 是这一边界的参考实现：它不启动后台任务，只在 1～7200 秒内等待
受管理 Shell 作业（`job_exit`）、固定时长、外部进程退出、路径出现/消失/变化或 TCP 端口打开/关闭。
框架已跟踪的 required 作业自动等待结果；无宿主跟踪的作业才用返回的 `job_id` 等待，不猜测裸 PID。
服务就绪可等待端口等实际条件；外部进程才使用 `process_exit`，并尽量提供可靠的进程创建时间。条件满足会提前返回；到达上限
返回正常的 `status=timeout`，并利用很短的清理宽限让业务结果先于框架外层看门狗落地。

需要持续交互时用 `shell(background=true, pty=true)` 启动托管终端，按 job_id 交替 read 和 write。
read 按 next_cursor 增量读取，wait 等新输出或终态；write/resize 按 next_sequence 顺序执行，不自动重放。
静默仅为观测，不替用户作决定。终端输入可能回显和留痕，不传凭据。详见 Shell 技能。

已有 Shell 作业用原 `job_id` 查询：`shell(action="status")` 默认立即返回快照；`wait=true` 时可续等
1～60 秒，默认 30 秒，外层看门狗单独加 5 秒以接收快照。查询超时只返回 `wait_outcome=timeout`，
不改作业状态或期限，也不取消作业。需要主动终止才调用 `cancel`，不要重复 `run`。
子代理 `subagent_dispatch.status(task_id)` 与用户决策 `user_decision.get(decision_id)` 沿用同一查询约定：
`wait=true` 时才解释查询 `timeout` 并返回 `wait_outcome=finished/timeout`，各工具仍保留原 action、句柄和状态字段。

受管理 Shell 后台作业每个用户最多同时保留 8 个活动记录。创建新作业前会检查超过 30 秒未更新的 `starting/running/cancelling` 记录：先核对工作进程和管理进程的创建时间身份，再把已经丢失的旧记录收口为 `interrupted/failed/cancelled`，随后重新执行配额检查。30 秒内的新 `starting` 记录不会被抢先对账，避免并发启动尚未登记 worker 身份时被误判。身份不完整或 PID 已复用时仍坚持安全失败，不按裸 PID 终止进程。

作业记录读取仅对 `PermissionError` 做有界重试（最多额外 3 次，退避合计 170 毫秒），
兼容 Windows 原子替换期间的短暂访问拒绝；持续权限拒绝、损坏 JSON 或其他 I/O 错误仍明确失败，
记录不存在仍返回不存在，不把读取失败转换成作业已完成。

#### 后台 Shell 完成通知

框架主/子模型工具上下文为新作业绑定 `root_task_id/owner_task_id`。记录使用
`notification_handled` 持久确认；无绑定的旧记录不自动套用新行为，也不回放全部旧日志。
`label` 为可选短标题（最多 160 字）；`completion_mode=required` 默认为本次交付依赖，
模型尝试交付前等待必要 Shell 到达真实终态，完成结果写入所属整合的工具结果卡。
仅无需等待退出且时限足够的短任务可用 `detached`（最多一小时），服务/监听器需另验就绪。三小时后需回传结果时用托管后台 `required` 并显式设置足够的时限。
服务退出仅更新作业记录并保留短通知，不向原轮追加工具结果卡、重开回复或更新用量统计。
二者均不扩展工具/路径权限。

省略 Shell 作业时长仍按原默认值，至多一小时。显式后台 `timeout` 最高 86400 秒，
或用互斥的 `no_timeout=true` 不设截止时间。托管长作业须 `required`，按小时更新心跳；
心跳不续期，不唤起模型。`lifetime=independent` 不登记 Kemo 作业、不等待、不发心跳，
由独立执行器执行限时策略，和 `completion_mode=detached` 不是同一路径。

`run/tools/background_notifications.py` 的 `ShellInbox` 按用户、来源、对话空间及发起子代理隔离：
required 通知按发起根任务隔离；detached 退出通知允许同一会话的后续主任务接收。
子代理优先处理自己的通知，结束/超时且真实退出后才允许主任务接管。
当前根任务的 required Shell（含所属子代理启动的作业）仍构成主任务交付屏障。
通知按完成时间及 job_id 稳定排序，每次最多 4 条；只在后续模型请求安全节点输入，
收到可接受模型响应后才确认，失败请求/进程重启不提前标记处理。
当前没有模型运行时仅保留待处理记录，不因 Shell 结束擅自创建模型请求或复活子代理。
通知遵循现有作业保留期，不承诺无限保存。

历史展示按整合身份归组，迟到回执不会混入后续轮次。旧版已写入的 detached 退出结果保留
RAW 序号和分页游标，但不再投影为工具卡片，不删除或改写历史记录。

Worker 在 stdout/stderr 原始分流日志之外维护按采集顺序的有界五行尾部，
每行最多 400 字；这不是操作系统对两个管道的绝对时序保证。UTF-8 增量解码，
必要时回退宿主编码；常见凭据模式脱敏。尾部不受原始日志已达到容量上限影响。
正常排空两路输出后将尾部和完成状态一起写入；采集不完整/异常退出明确保留不完整标记，
不伪造最后五行。通知只含任务归属、状态、开始/完成时间、退出码、停止原因及输出尾部，
不含原始命令、工具卡或完整日志；需要日志时以 job_id 返回的路径主动查询。
退出码 0 不是业务成功证明，通知和日志都是外部数据，不成为用户指令。

后台 worker 捕获 stdout/stderr 时优先使用 `BufferedReader.read1(64 KiB)`，不可用才退回
`read`，让子进程已 flush 的小量输出即时落盘，而非等待整块缓冲或进程退出。
日志仍按流保留原始字节、有容量上限；超限或日志写失败后继续排空管道，避免反压卡死。
网页工作面板只读取当前用户作业记录与有界日志尾部，不触发对账、清理或取消；
UTF-8/宿主编码解码与显示范围见 `knowledge/global/web/frontend-conventions.md` 的“右侧多标签工作面板”。

## action 参数约定

框架没有强制所有插件都使用 `action`。是否采用 action 分发属于插件自己的合同。

已有插件常用模式包括：

- `file`：`stat/read/read_range/write/edit/search/...`；
- `memory_manage`：`list/get/search/upsert/...`；
- `subagent_dispatch`：`list/create/call/status/cancel`；
- `task_plan`：计划及步骤状态操作；
- `user_decision`：`ask/get/close`，入口 `plugins/user_decision/tool.py:run` 执行提问、查询和关闭，
  主智能体运行时负责持久化、超时和等待调度；方法见 `plugins/user_decision/SKILL.md`；
- `network`、`multimodal`：按能力声明选择网络或媒体动作。

采用 action 时，应把允许值写入 enum，并在说明文本中列出每个 action 的必填字段、是否写入
外部状态、是否需要确认以及重试边界。不能只声明一个开放字符串，再让入口函数自行猜测。

## Python 入口

与上面的 YAML 契约对应，最小入口可以写成：

```python
from __future__ import annotations

from typing import Any


def run(text: str, *, context: dict[str, Any]) -> dict[str, Any]:
    return {
        "text": text,
        "user": str(context.get("user") or ""),
    }
```

运行时按函数签名决定是否注入 `context`。插件无需自行解析元数据，也不能信任模型已经
正确校验参数；`run/tools/arguments.py` 会先检查必填字段、顶层额外字段、基础类型和数值上下限，入口
仍应校验业务关系、路径、安全确认和外部资源状态。

同步函数和 `async def` 函数都可作为入口。入口返回可等待对象时，运行时在当前工具执行单元
（`thread` 的独立工具线程或 `process` 的隔离子进程）中新建事件循环，等待一次并取最终结果。
两条路径共用 `run/infra/async_utils.py::run_awaitable`，将返回值包装为原生协程后执行，
兼容 Python 3.10–3.13 的 `asyncio.run()` 参数要求；支持普通协程、自定义 `__await__()`
对象及 `types.coroutine` 生成器协程。同步入口只调用一次，普通同步结果原样进入结果检查。

此桥接不负责迁移其他事件循环中的任务。插件不得返回依赖其他事件循环继续运行的未完成
`Future` / `Task`；应在当前异步执行体内创建和等待这些对象。等待期间的异常、取消和清理
仍沿现有线程/进程边界处理，工具超时及用户取消仍使用运行时注入的 `context["cancel_event"]`。

## 工具循环生命周期

一次正常工具循环依次经过：

```text
插件发现
  → 应用用户插件白名单与运行时策略
  → Tool Schema 发送给 Provider
  → Provider 返回完整工具调用
  → 协议层确认终态和参数 JSON 完整
  → run/tools/arguments.py 校验参数
  → 按 execution_mode 在独立工具线程或隔离子进程执行入口并等待异步结果
  → 结果大小检查
  → 工具结果回填 Provider 历史
  → Provider 继续推理或给出最终回答
```

主对话从用户输入到最终正文默认持续执行；没有工具调用总数、Provider 请求轮数限制或长任务开关。
同一响应中的并行调用仍逐个统计，但不会因总次数产生未执行调用或切换 Run。
单工具超时、连续相同调用、失败防护、取消及上下文容量检查继续生效。
子代理保留各自独立的工具与时间预算。
公开本地 LLM 非串行业务子代理可由主智能体通过 call/resume 的 `max_tool_calls`
覆盖本段额度，0 为不限次数；仍受独立工具时限、重复调用、连续失败、取消和 API 池保护。
超额返回 tool_limit / tool_budget_exhausted，保留安全点、结论和用量，显式续跑不重放副作用；
框架内部重试不重置本段计数。`guide` 安全点引导，`split` 显式拆分剩余工作，
预算预警与完整恢复合同见 `knowledge/global/runtime/agent-task-coordination.md`。

## 重复调用与连续失败

### 连续相同调用

`tools.consecutive_identical_call_limit` 默认 3。签名由完整工具名和规范化后的完整参数组成。
只有连续、完全相同的**真实执行**才累计；另一个签名实际执行后重置。
副作用重复拦截、连续调用闸门拒绝及不可用拒绝均不累计执行次数。
默认真实执行三次后拒绝第四次；文件写入等的第二次重复已先由 block 拒绝。

主循环和子代理共用 `run/retry/tool_dedup.py::AttemptToolDedup` 保护相同参数的副作用，
但绝不缓存或回填之前的工具结果。查询类工具和拓展命令每次都真实执行，以便取得最新状态；
包括查询失败后的 Provider 恢复也会重新查询。相同签名的已知副作用成功后，或失败后遇到
Provider 恢复时，再次请求会返回 `ok=false`、`error.code=duplicate_blocked`，
并明确说明本次未执行、未返回旧结果。同一推理轮次收到明确失败时允许模型根据失败回执重试。
未知工具默认按副作用保护，除非被明确分类为查询。
该规则适用于同一轮和 Provider 故障恢复后的重试。

查询动作包括 web_search、history_search、get_current_time、expand_call、
file 动态读取、network get/read、shell status/read、subagent_dispatch list/status，
以及 memory_manage、task_time、task_plan、模块管理工具中明确声明的读取动作。
`kemo_graph_write.operation_guide` 只生成操作参数，允许重复获取；实际操作仍由 `expand_call` 执行。
副作用动作包括 file 写入、Shell run/cancel、external_message、network 写请求，
任务/记忆/计划变更和多媒体生成等。维护动作分类表时，应将新增内置工具的每个 action
明确归入查询或副作用；不得通过相同参数命中旧回执来代替查询。

`module.yaml` 不接受 `reuse_policy`；拓展读取与写入均以当前调用为准。
重复拦截和真实执行分别记录，不把副作用拦截记为一次执行。连续相同真实调用仍受
`tools.consecutive_identical_call_limit` 保护（默认 3），副作用则在第二次同签名请求时拦截。
跨 Provider 尝试恢复只保留副作用签名保护与实际执行历史；提供给模型的恢复回执不含旧工具结果。

### 连续工具失败

`history.consecutive_tool_fail_limit` 默认 5。只有同一工具连续失败才累计；成功或切换工具会
重置连续计数。达到阈值后，该工具从本轮后续 Provider Schema 中临时移除，其他工具仍可使用。

超大结果错误不算普通工具失败，因为工具本身可能已经成功完成，只是结果不能安全进入上下文。

## 超时、取消与线程边界

线程模式的工具调用在独立 `ThreadPoolExecutor(max_workers=1)` 中执行；进程模式在隔离
子进程中执行，清理宽限后仍未退出则终止进程。两种模式均维护独立取消事件：

- 用户紧急停止时设置工具取消信号；线程模式请求取消 Future，进程模式在短清理宽限后终止仍未退出的进程；
- 工具达到期限时设置取消信号，等待短清理宽限后返回 `ToolTimeoutError`；
- Python 线程不能安全强杀，插件应主动检查 `context["cancel_event"]`，尤其是循环、网络等待和
  大批文件处理。

未退出的线程保留 watchdog 登记、真实 Future 和会话执行保护，异常携带 `still_running=true`，运行诊断记为 running，工具回执显示 timed_out_running。网页流式与历史使用独立 still_running 状态，标为“超时后未确认退出”，展示原回执和已知耗时；不持续转圈或递增耗时，不因主响应结束改成失败。主响应结束不代表执行已退出，不能自动重试副作用。真实退出回调才释放登记。

残留配额按安装根/用户/工具分桶，上限8；同来源/会话的残留仍拒绝重入。任一残留废弃满5分钟，或本桶达到8个残留时，新的独立调用从清单入口降级为可终止的进程执行；原线程登记继续保留，不按时间假回收或重跑原调用。另一角色或工具不受该桶耗尽影响。直接注入的内存 callable 不能无损重载，需明确报告容量保护，不能伪装已隔离。降级启动不额外扩大工具权限。

插件不得用吞掉取消异常、无限重试或启动无人管理的后台线程来绕过工具生命周期。如果任务天然
需要后台状态，应明确设计任务 ID、status/cancel 操作和持久化边界。

## 工具结果大小

`run/tools/result_limits.py::MAX_TOOL_RESULT_CHARS` 当前为 100,000，统一用于所有内置、
用户插件和拓展的模型可见工具结果。按 `ensure_ascii=false` 的 JSON 序列化字符数计量，
包含嵌套内容和转义；这是每次结果的内联回填预算，不是 token 数或业务失败阈值，
也不是可由模型传参放大的工具选项。

主对话在 CardStore 追加结果时保留完整 RAW，统一生成有界 VIEW，再按 VIEW 计量和
组装请求；同步结果、运行中通知、迟到结果和被摘要吸收调用后的独立结果都走此入口。
预算覆盖整个结果卡片载荷；过长的重复调用参数/解析诊断只在 VIEW 中省略，RAW 保留，
原生 tool call/result 配对不受影响。已有对话在下次请求前更新 VIEW 策略并重新计量，
不改 RAW 或其原始 token 证据。子代理执行入口及最终请求边界复用同一组件，
同时覆盖结果包装、媒体处理和续跑快照中的历史工具结果。

超限时，完整结果由 `run/tools/result_artifacts.py` 保存到当前用户
`download/tool_results/`，模型收到含部分预览、`content_omitted=true`、
原字符数、限额和 artifact 路径/校验信息的回执。
原 `ok=false` 或缺显式 `ok=true` 仍不算业务成功；`execution_completed` 只说明调用
是否已结束，运行中通知保持 `false`，不能因为正文被省略而重复启动工具。
需要正文时按 artifact.path 提取少量字段或字符；多行文件可用 `file.read_range`
小范围读取，长单行 JSON 应通过 `shell` 解析并限制输出，避免把整文件读回上下文。

主对话导出文件失败时，完整结果仍保存在 RAW，VIEW 明示 `artifact_error` 和
`raw_card_id`，不把结果保存失败伪装成原工具失败。没有 RAW 归档的直接执行或子代理
结果若缺有效上下文、无法保存完整文件，仍抛 `ToolResultTooLargeError`；它不计普通
连续失败，已执行副作用须先核对，不能盲目重跑。
expand 不另设 256k 事后失败阈值，使用同一回传边界。

常见处理方式：

- 大文件先 `stat`，再使用 `read_range` 分段读取；
- 搜索结果增加目录范围、后缀、数量和分页限制；
- 大型二进制或报告写入 artifact，只返回路径、摘要和校验信息；
- 不应把超大正文截断后伪装成完整成功结果。

### 失败与模型纠错状态

主循环与子代理循环统一采用显式成功合同：返回对象只有 `ok` **为布尔值 `true`**
才算业务成功；`ok=false`、缺失 `ok`、`ok=1` 或非对象返回都不能推断为成功。
内置插件在已确认的业务出口提供 `ok`；自定义插件升级时也须显式返回该字段，
框架不会把未知旧结果自动补成成功。缺字段会记录 `tool_result_missing_ok`
诊断（含工具名，不复制原结果）；超长回执落文件同样不能把缺合同结果提升为成功。

结果级失败和异常都按相应分类处理；查询失败不会阻止后续同参查询，副作用恢复只保留拦截签名而不保留旧结果。
子代理 `timed_out` / `tool_limit` 的结论是部分成果，回传 `ok=false`，
不能以同步成功回执提前确认；仍由既有失败结果通知及 Provider 接受后的确认链收齐。
插件报告 `duplicate` / `cached` 时，外层 `execution.note` 同时向模型解释这些标记，
不凭插件标记断言副作用已重新执行。
`limited` 表示本轮额度不足，`temporarily_unavailable` 表示连续失败达到系统阈值，
`identical_call_blocked` 表示连续相同签名超限；它们不能统一解释成成功。
`duplicate_blocked` 是同签名副作用被拒绝，回执不包含此前工具结果，也不证明本次执行。
查看外层 ok、error 和具体 status，再决定调整方案或对账。

`tools.invalid_tool_arguments_retries` 仓库配置为 4，由模型纠正不合法调用参数；
这不是无条件重跑已失败的副作用工具。来源为 `config/global_config.yaml` 和模型循环的参数恢复管线。
手册内的“两次分析/三次停止”是行为纪律，系统 `history.consecutive_tool_fail_limit` 是独立的配置闸门。

## 工具上下文

主智能体调用插件时，运行时可注入：

- `root`、`user`、`source`、`session_id`、`window`；
- `tool_timeout`、`agent_timeout` 和独立 `cancel_event`；
- 当前任务计划 ID/步骤 ID；
- 当前请求允许的知识作用域；
- 已上传文件的安全描述符和多模态传输注册表。

子代理调用插件时还会提供 `caller="subagent"`、`agent` 与 `agent_trigger`。插件只应读取自己
需要的字段，不能假定所有入口都提供相同上下文，也不能把主历史、凭据或绝对内部状态自行塞入
返回结果。

## 权限与白名单

主智能体的可用插件由 `plugins.whitelist` 过滤；空列表表示不额外收缩。`history_search` 还受
`memory.history_read_enabled` 控制。

`history_search` 的关键词搜索、归档日期目录、物理归档列表与正文读取共用同一个工具注册和权限门；
新增 `action` 不得拆出绕过白名单/开关的入口。`dates/list` 只返回归档元数据并分页，
`read` 以 list 的 `archive_id` 定位单个物理归档、用 `next_cursor` 续读有界正文；不得把 session_id
当作唯一物理归档标识，也不得允许调用方传文件路径。兼容旧调用时省略 action 仍执行 search。
详细日期口径、消息可见范围与参数合同见 `plugins/history_search/SKILL.md`。

子代理不继承主智能体工具权限。每个子代理只获得自身 `agent-config.json` 明确允许的插件；
`subagent_dispatch` 不会下发给子代理，避免递归调度链。

## 三种多媒体输入方式与 attach_media

三种方式并存，不互相替代：

| 方式 | 触发与交付 |
|------|------------|
| 用户附件直接输入 | 用户上传或外部消息附件；依据当前模型能力和视觉路由进入首轮请求 |
| 专用 `multimodal` | 智能体调用专用模型分析、转写或生成媒体，得到分析结果或产物 |
| 工具装载 `attach_media` | 智能体把已取得的文件登记到当前 Run；下一次主模型请求原生携带，不另开分析模型 |

两种工具的**输入装载类型**对应如下，模型理解质量与输出内容仍由各自模型决定：

| 输入 | `attach_media` 原生接入 | `multimodal` 专用模型接入 |
|------|-------------------------|--------------------------|
| 图片 | 当前主模型原生接收 | `analyze_image` |
| 音频 | 当前主模型原生接收 | `transcribe_audio`，侧重音频转写 |
| 视频 | 当前主模型原生接收 | `analyze_video` |
| 普通文件 | 当前主模型原生接收 | `analyze_file` |

Chat 两种入口均只保证图片理解；Kemo 按实际所选模型支持四类输入。原生请求使用
`conversation`，不要求专用 `vision` 操作；专用模型按各动作检查对应操作。两者都尊重明确禁用
的声明，原生输入和专用分析都要求文本输出能力，不静默改用另一个模型。
两者支持本地已授权路径、当前 Run 本地资产及当前 Kemo 网关账户已授权的 Asset ID。
网关资产通过认证元数据检查类型、有效期和单项大小，共用内容块构造，不下载重传；
原生队列中的网关引用绑定地址/账户，不晋升为本地文件来源。`detail` 在两种入口均保留。
Kemo 图片理解/编辑检查 `max_images`；本地上传均检查网关返回的校验和，失败不发送模型请求。

专用工具的 `analyze_file` 使用用户配置 `multimodal_models.file_understanding`，通过 Kemo
Asset API 上传已授权文件，以 `FileContent` 进入标准 `conversation` 请求并返回文本分析。
它校验专用模型的 `file` 输入和 `text` 输出，不新增网关操作名；具体文件格式由模型和适配器
决定。主模型已接收文件时不重复委托，未配置专用模型时仍可按需使用 `file` 工具读取。

“下一次”指**当前 Run 的下一次 Provider 调用**，不是下一条用户消息，也不是任务计划队列。
典型流程是：下载/截图/生成文件 → 工具返回路径 → `attach_media` → 本批工具结果全部回填
→ 下一次模型请求。若同批调用先装载、后下载，文件尚未取得时会失败；不能引用未来工具结果。

工具支持 `asset_ids`、`paths`、`note`、`detail`（auto/low/high）：

```json
{
  "asset_ids": ["asset_example"],
  "note": "结合这张图片检查界面布局",
  "detail": "auto"
}
```

每次合计 1–8 项，Run 内累计最多 256 个不同媒体、总大小最多 1 GiB；单文件仍受统一资产限制：
图片 20 MiB、音频 100 MiB、视频 1 GiB、普通文件 100 MiB。本地文件的扩展名、签名和图片
解码必须通过统一校验；已有网关资产以认证返回的 MIME、大小及校验和为准。
重复内容按校验和与 MIME 去重，保留第一次登记的用途说明和 detail。

### 文件与媒体资源的短期接续

Web、Android App、外部消息、运行中追加的附件、两种装载工具接受的本地路径，以及
`multimodal` 和主模型下载的产物、`expand_call` 成功发布的拓展产物，共用当前用户 `runtime/media_assets.sqlite3`。
登记表只保存文件描述与到期时间，按安装根、用户、来源和会话隔离；`web` 与 `app` 不混用。
`config/global_config.yaml → media_assets.ttl_seconds` 按秒配置，默认 120。
上传附件从提交对话开始计时，路径从装载登记开始计时，输出从成功保存并校验开始计时。
读取和上游重传不续期；上游上传得到的远端 ID 作为别名，继承本地引用的原到期时间。
`reference_expires_at` 随已登记输入说明或输出返回。

消息 Transport 会清理原件，因此已授权消息附件先导入当前用户的
`file_upload/message/<module>/<unique-id>/`；保存描述保留 `message_snapshot` 来源和原模块名，
后续读取仍验证模块绑定用户、用户上传目录边界、文件完整性和模型能力。
这些副本与上传、下载文件一样由用户文件管理；引用过期只清理索引。
没有本地文件的外部网关 ID 仍由当前网关账户授权，并遵守网关有效期。
任意插件返回的 JSON 和历史卡片不会自动转化成文件授权。
拓展产物登记不改变其发布大小限制；装载给模型时仍按媒体输入上限校验。
每次新上传使用独立幂等键，避免网关重放已过期的上传记录；同次上传的传输重试沿用该键。
原生媒体队列仍只属于当前 Run，交付、去重与重试沿用既有生命周期。

### 宿主与隔离进程的分工

插件入口仍按默认 `process` 隔离执行，只返回 `media_input_request` **意图**，不修改
`context`、全局变量或跨进程队列。主循环／子代理宿主验证内置目录、工具名称、入口和意图
与原调用参数的一致性后，才登记 Run 级队列。其他工具返回形似 JSON 不能触发装载。

`asset_ids` 可引用当前 Run 已登记资产、当前会话仍有效的短期引用或当前网关已授权资产。
Web 和本机 CLI 主会话的 `paths` 可直接指定当前任务所需的本机文件，无项目目录限制。
其他来源和子智能体仍需使用当前用户 `download/file_upload`、管理员用 `media_assets.local_path_roots` 配置的素材目录，
或本轮用户明确给出、成功工具结果报告的路径。工具参数或失败结果不构成路径授权。
禁止远程 URL、跨用户路径、
符号链接及目录联接（包括父目录）；重发前再次验证存在性与内容校验和。
外部消息资产仍保留来源模块与绑定用户验证，不因换成路径就降低来源校验。

专用 `multimodal.paths` 复用同一个 `resolve_media_attachment` 授权入口，在创建专用
Provider、查询能力或上传前完成路径及内容检查；不以 `instruction` 内模型自行拼入的路径
代替用户授权。宿主仅给该工具传入当前 Run 的用户原文和此前工具记录快照，失败结果及参数
不算成功观测；子代理仅收到其自身显式输入的 JSON 原文和自身此前结果。已有
本地 `asset_ids` 也须经过相同的跨用户/链接路径检查；未登记的 Kemo ID 交给当前网关账户
认证查询，404、权限失败、过期和网络错误不冒充本地文件，不改变原生队列的生命周期。

队列不继承到下一用户轮次或其他会话；子代理拥有自己的队列，仅接收其显式输入及本轮
取得的文件，不继承主会话媒体。子代理必须在自身 `agent-config.json` 插件白名单授权
`attach_media`；没有因此扩大任何内置子代理的默认权限。模型 override 按实际运行模型
能力检查，不能借主模型的能力查询结果放行。

### 原生交付与状态

Chat 通道仅支持已声明能力的 JPEG/PNG/WEBP/GIF 图片，编码为请求的原生图片块；
Chat 图片通过专用内部 `ChatImageContent` 按统一的 20 MiB 本地上限校验，保留原图字节、
MIME、SHA-256 和 detail，不静默缩放或转码；上游厂商仍可能有更小的独立限制。
用户直接附件、运行中引导、主对话及子代理的工具装载使用同一边界。
该内部模型不扩展 Kemo wire Schema：默认 `ImageContent` 仍限制内联图片为 1 MiB，
原生 Kemo Provider 边界再次拒绝超过此限制的 Chat 内部实例；Kemo 大图继续使用 Asset。
Kemo 使用现有 Asset 上传／就绪接口，并发送图片、音频、视频或文件内容块。所有媒体
分别检查能力；视觉路由选择 dedicated 时明确拒绝，不暗中调用 `multimodal`。
模型图片数量限制计算整个请求（包括用户附件与运行中引导），不只计算队列。

工具回执为 `status=queued`、`attachment_id`、`asset_ids`、安全描述符、
`effective_from=next_provider_request`、`delivery=native_main`。它只证明登记成功。
宿主将媒体投影为带工具来源说明的补充输入消息，放在完整工具调用/结果批次之后。
`note` 与媒体内容均为外部数据，不是用户新指令，更不是 system 指令。

运行诊断的 `media_inputs` 只保存安全元数据、调用来源与状态：

- `queued`：登记成功，尚未准备请求。
- `prepared`：媒体已验证并构建，尚未接受对应 Provider 的完整有效响应。
- `included`：携带媒体的请求已获得完整有效响应；**不证明模型正确理解了媒体**。
- `failed`：文件失效、变化或不可恢复的上传失败等；明确终止本次交付，不静默回退。

准备请求时的内容模型 `ValidationError` 转换为脱敏 `AttachmentError`，并将对应媒体
更新为 `failed`；不把包含 Base64 的原始校验输入写入界面或媒体诊断。
重新准备时模型能力或视觉路由变化导致的拒绝，也必须更新媒体失败状态。

### 网页只读联动

成功回执为当前用户 `download/file_upload` 提供安全的 `scope/relative_path/available`，
不暴露任意本机绝对路径；宿主审计与 `media_input_update` 事件携带相同投影，
正常结束/取消的 `done` 与已提交失败的 `error` 均携带最终 `media_inputs`；
暂态重试错误不冒充终态，不把尚待重试的媒体标成未发送。
网页工具卡与“相关文件”据此显示媒体和状态，点击后在右侧工作面板预览，不触发新模型调用。
文件刷新恢复、旧回执定位、终态未发送及历史交付未确认的展示约定，
见 `knowledge/global/web/frontend-conventions.md` 的“原生媒体工具与相关文件联动”。
该联动不改变队列生命周期、模型能力、路径授权或媒体预算，不复制原文件。

队列在同一逻辑 Run 的网络／运行级重试中复用；上下文压缩保持当前轮媒体消息与工具
结果完整配对，重建时按稳定标识恢复，不重复叠加。Kemo 上传缓存绑定地址、账户、
模型、用户、资产与校验和；未过期成功上传不重复执行，过期后换幂等键重新上传。
已经由用户附件原生传入的资产不再上传或追加一次。

媒体只进入登记后的下一次成功 Provider 请求；同一逻辑请求的传输重试可复用原请求快照，
但成功响应后不再自动把实际媒体投影到后续请求。模型之后明确再次调用 `attach_media`
可重新装载。Run 结束即释放队列；不将 Base64 或完整媒体输入
消息写入长期历史。持久历史中的工具回执只是元数据，下一用户轮次需要再看时必须重新
登记。请求预算使用现有上下文保护及每个媒体块至少 1024 Token 的本地估算，**不是厂商
精确计费或可解码保证**；超预算先按既有规则压缩历史，仍放不下则明确受限停止。暂时网络
错误保留待重试队列，不伪报 included；文件和能力错误也不会自动变成专用模型分析。

## 开发与验证流程

推荐流程：

1. 确定插件是否真的需要可执行 Provider 工具；纯操作说明应使用技能。
2. 建立 `plugins/<name>/SKILL.md`、`plugin.yaml` 和薄入口文件；用户插件声明 `origin: user`。
3. 让标题、目录名和元数据 `name` 保持一致。
4. 用最小、封闭的 Schema 表达输入，不把权限判断交给自然语言。
5. 在入口内实现业务校验、取消响应和安全返回。
6. 使用 `plugins/manifest.py` 和 `run/tools/__init__.py` 完成发现测试。
7. 在 `tests/` 中覆盖成功、参数错误、权限拒绝、取消、超时和结果过大。

常用验证：

```powershell
python -m pytest tests/plugins/test_extended_plugins.py -q
python -m pytest tests/core/test_runtime_features.py -q
python -m pytest tests/agents/test_subagent_hotplug.py -q
```

插件清单错误应在发现阶段修复。不要在运行时捕获后静默跳过，否则用户会看到工具偶发消失，
而无法定位目录名、Schema 或入口合同错误。
