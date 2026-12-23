# 任务与定时调度功能说明

本文集中说明一次性多步骤任务计划和按北京时间运行的 Cron 任务。两类任务共用用户隔离、持久化和运行安全边界，但状态机与创建字段仍按各自章节执行。

## 系统自动维护入口与前提

`cron/task_cron_system/` 的定义由系统调度维护，不是用户通过 task_time 创建的普通任务：

| 定义 | 自动职责 | 判读边界 |
|---|---|---|
| `expand_update.json` | 按适用配置刷新拓展 | 未授权、未激活或关闭采集的连接不因定时器获得访问权 |
| `perception_update.json` | 刷新感知出口 | 文件重读不等于重新采集；失败不能伪造更新时间 |
| `memory_periodic_scan.json` | 重建临时重要记忆视图 | 基于当前获准来源重建热画像，可补标签与关联，不改分层正文 |
| `memory_daily_consolidate.json` | 按 `memory.fragment_maintenance` 执行本地查重、增量智能整理与归档补导 | 保留原任务 ID；四层均可同层同域重组，不确认替代、不执行遗忘 |
| `memory_promotion.json` | 审阅到期/达到条件的临时记忆并推进晋升、归档 | 阈值来自有效 memory.tiers；按实际存储与审阅规则，不由主智能体手动搬库 |
| `session_lifecycle_sweep.json` | 空闲会话、空会话、租约与遗留状态巡检 | 活跃执行与租约受保护，不能只按时间删状态 |

这些动作依赖 RuntimeHost/调度运行、对应任务启用、配置/用户适用、执行成功以及必要的跨进程 lease。
定义存在、状态 enabled 或已到 next_run_at 都不等于动作已完成，应核对实际日志与结果；任务重启、
deadline 和失败退避仍按下文状态机约束。频率来自有效配置与系统任务定义，不在手册另造固定周期。

记忆碎片整理按 `agents.daily_memory_review_time` 中的北京时间时点执行。恢复时跨过多个到期时点至多补一次，再推进到下一未来时点。定时整理、热画像巡检和在线整理共用同一档案的跨进程租约。自主模式无需逐项确认，无新候选不调用模型。`preview` 只在任务结果中统计本批重复候选（`requested`、`more`），不保存候选清单、不改写碎片，已提交的归档仍会补导。`merged` 为本地合并数，`merge` 为语义合并移出的片数，`split`、`compact`、`archive`、`classify`、`link`、`unlink` 分别统计对应操作。`more` 表示后续还有批次；`archive_pending`、`deferred`、`stale` 或 `rejected` 非零不能视为全部落地。

仓库 `cron.session_idle_close_seconds` 为 5400 秒，实际用户配置可覆盖；Web 空会话清理宽限由
`run/history/web_lifecycle.py::WEB_EMPTY_GRACE_SECONDS` 定义为 90 秒。空闲归档与 Web 空会话
清理是不同条件，不能推广为所有 source 的统一倒计时；关闭/归档不意味着允许隐式重开只读历史。

## 定时任务创建规则

定时任务存储在 `users/<user>/task_cron/cron_<8hex>.json`，由 `CronStore` 校验并由 RuntimeHost 调度。所有用户任务都以北京时间（Asia/Shanghai，`+08:00`）保存和计算。

- `timeout`：正整数秒，范围 1–86400；新任务未指定时继承有效的 `agent_runtime.default_timeout`（全局初始值 1800 秒）。
- `no_timeout`：布尔值，为 true 时取消 Cron 总执行时限；不能与 `timeout` 同时存在。
- 更新时省略时限字段会保留原设置；显式传入 `timeout`、`no_timeout=true` 或 `clear_timeout=true` 可替换或恢复继承，三者互斥。
- 后台调度、前台扫描和手动执行共用单次执行时限。Cron 到点只发取消信号，执行器仍未返回时保持运行态；工具和子代理的独立预算及退出保护不变。系统维护任务不使用用户 Cron 的时限。
- 因时限停止不计入成功次数。任务确认退出后，默认记为 `timed_out`，`last_stop_reason=timeout`；显式允许超时重试且满足重试条件时进入 `retry_wait`。宿主主动停止仍走取消路径。无法确认执行退出时暂停并等待人工核对。

### 正确创建管线

自然语言时间不能由主智能体直接猜测：

```text
用户描述“每天早上九点……”
  → 调用 time_plan 子智能体解析
  → 得到自包含 prompt、type 和调度字段
  → task_time(action="create")
  → CronStore 原子写入
```

修改自然语言任务时先 `task_time get`，再由 `time_plan` 解析修改，最后 `task_time update`。删除前也必须先读取并确认目标。只有调用方已经拥有完整、确定的结构化时间时，才可跳过 `time_plan`。

### 任务类型

| 类型 | 字段 | 规则 |
|------|------|------|
| `once` | `next_run_at` | 单次北京时间 ISO 8601；活动状态必须非空，执行完成后终态为 `completed` 且终态可清空 |
| `daily` | `time` 或 `times` | 每天一个或多个固定 `HH:MM`；`next_run_at` 保存最近计算出的下次时间 |
| `weekly` | `weekdays` + `time`/`times` | ISO 星期 1=周一、7=周日；“工作日”表示周一至周五 |
| `monthly` | `month_days` + `time`/`times` | 每月指定日期；当月不存在 29/30/31 时跳过，不向月末回退 |
| `recurring` | `interval_seconds` | 用户工具要求至少 60 秒；系统内部任务可以使用更短受控间隔 |

日历任务可用 `start_date`、`end_date` 设置首尾包含的北京时间生效日期，并用 `max_runs` 限制成功执行次数；框架维护 `successful_runs`。到达结束日期、没有下一次合法时刻或达到次数上限后，任务自动进入 `completed`。`once` 不能包含重复调度字段；`recurring` 不能包含日历调度字段。

### 当前扁平 Schema（V2）

```json
{
  "task_id": "cron_a1b2c3d4",
  "title": "每日状态汇总",
  "prompt": "读取当前运行状态并向用户汇总异常；没有异常也要明确报告正常。",
  "user": "alice",
  "type": "weekly",
  "weekdays": [1, 3, 5],
  "times": ["09:00", "20:00"],
  "start_date": "2026-12-02",
  "end_date": "2026-12-12",
  "max_runs": 10,
  "successful_runs": 0,
  "next_run_at": "2026-07-24T09:00:00+08:00",
  "latest_run_at": "",
  "status": "enabled",
  "created_at": "2026-07-23T13:00:00+08:00",
  "exec_mode": "agent",
  "timeout": 1800,
  "schema_version": 2,
  "retry_max_retries": 0,
  "retry_initial_seconds": 60,
  "retry_max_seconds": 900,
  "retry_on_timeout": false,
  "retry_attempts": 0,
  "retry_at": ""
}
```

| 字段 | 说明 |
|------|------|
| `task_id` | 用户任务必须为 `cron_` + 8 位小写十六进制 |
| `title` | 非空标题 |
| `prompt` | 非空、自包含的执行提示词，不能依赖创建时对话上下文 |
| `user` | 现有内部用户名 |
| `type` | `once` / `daily` / `weekly` / `monthly` / `recurring` |
| `next_run_at` | 北京时间 ISO 8601；终态可为空 |
| `latest_run_at` | 最近运行的北京时间 ISO，未运行时为空 |
| `status` | 当前状态 |
| `created_at` | 北京时间 ISO 8601 |
| `exec_mode` | 普通用户任务使用 `agent`；其他模式属于框架内部编排 |
| `start_date` / `end_date` | 可选的北京时间生效日期，首尾包含 |
| `max_runs` / `successful_runs` | 可选成功次数上限与框架维护的成功次数 |
| `timeout` / `no_timeout` | 可选单次执行总时限与不限时开关；省略 timeout 且 no_timeout 不为 true 时继承全局默认 |
| `schema_version` | 用户任务文件版本，当前为 2 |
| `retry_max_retries` / `retry_initial_seconds` / `retry_max_seconds` / `retry_on_timeout` | 用户可配置的重试策略；默认 0 / 60 / 900 / false |
| `occurrence_id` / `attempt_id` | 框架维护；同一次计划触发共用 occurrence，每次执行使用新的 attempt |
| `retry_attempts` / `retry_at` / `last_failure` | 已使用的重试次数、北京时间的下次重试时刻、无错误正文的结构化失败摘要 |

Schema 拒绝未知或废弃字段，用户接口不能写执行代际和失败摘要。启动恢复会升级旧用户任务；直接读取旧文件也使用同一入口。迁移前将原任务文件备份到各用户 `task_cron/.before-v2/`，补齐 V2 字段，保留排期与原状态，旧失败和超时任务不会重跑。

升级前宜等运行中的任务退出。启动时会暂停上次未确认退出的任务，损坏文件保留原样并记录告警，不阻断其他任务恢复。若旧子智能体续跑快照因其定义变化而失效，先核对是否已产生副作用，再决定是否重新派发。

### 状态机

| 状态 | 含义 | 用户可直接设置 |
|------|------|----------------|
| `enabled` | 等待调度 | 是 |
| `paused` | 暂停 | 是 |
| `running` | 正在执行 | 否，调度器维护 |
| `retry_wait` | 一次计划触发失败，等待到期重试 | 否，可暂停、取消或修改配置 |
| `completed` | 单次任务完成 | 否 |
| `failed` | 最近执行失败；不会被轮询器自动无限重跑，需显式重新启用 | 否 |
| `timed_out` | 最近执行超时；周期任务需显式重新启用，单次任务需同时重新排期 | 否 |
| `cancelled` | 已取消的终态 | 是，通过取消操作 |

### 用户任务重试

重试仅对显式开启的用户任务生效。第一次失败后等 `retry_initial_seconds`，每次翻倍，最多等 `retry_max_seconds`；`retry_max_retries` 为额外次数，最多 10 次。只重试瞬态失败（连接/传输故障、408、429、上游 5xx 等）；取消、确定性错误、消耗型业务预算耗尽、显式不可重试与投递或退出未确认均不重试。Provider 内层重试耗尽后，若根因仍是瞬态故障，可开始新一次 Cron 执行。

重试沿用同一 `occurrence_id`，另建 `attempt_id` 和 Agent 会话；不恢复旧工具、Todo 或对话。等待期间不会启动同一任务的新周期，容量不足不消耗次数；重试成功后从结束时刻计算下一次，不补跑错过的周期。运行中不能编辑或删除；请求取消后仍保留运行状态，直到退出。等待期间可暂停、取消或删除；修改排期/策略结束旧重试链，只改名称、内容或时限不改原排期。已结束的单次任务须提供新的未来时刻才可启用。

网页编辑器和 `task_time` 开启重试时提示副作用。`external_message` 在实际投递前记录未确认回执；发送开始后没有明确结果（`send_unconfirmed`），即使发送进程已经退出，也不能自动补发。发送前的参数校验失败不算尝试投递。不要从模型正文猜测投递结果。以每日早报为例，技能确认已具备断点状态和稳定投递去重后，可选择 2 次额外重试、300/900 秒退避并开启超时重试。采集阶段恢复与消息幂等由技能使用自己的 `run-state.json` 或业务键处理，框架只负责触发新执行。

RuntimeHost 重启时把遗留 `running` 用户任务改为 `paused`，清空 `next_run_at` 并标记
`last_stop_reason=interrupted_pending_confirmation`，由用户核对副作用后显式重新启用；不立即重跑。系统任务对账不会把该暂停态重新校准成 enabled；运行状态接口的
`system_cron.pending_confirmation_count` 暴露待确认数量。
`cron.enabled=false` 或 `runtime_host.enable_background_scheduler=false` 时不会后台执行。

用户任务和系统任务的执行记录都只写入结构化运行日志数据库 `runtime/logs.sqlite3`。每次用户任务尝试单独记录，按 `occurrence_id` 分组查看；安排重试记为 `retry_wait`，并保留实际失败终态，成功才增加成功次数。运行诊断展示近期样本、已执行的重试次数、超时触发的重试次数和重试尝试的成功比例。用户任务失败只写受限的结构化摘要，不保存完整提示词或原始响应。系统任务仅在 `success` 且结果明确 `data_changed=false` 时省略逐次日志；变化为真或未知的成功、每一次 `partial` / `failed` 都立即尝试落盘，不按错误指纹抑制重复异常。

调度器另按用户、任务累计一小时统计，默认 `task_cron_system.success_log_flush_seconds=3600`：记录任务 ID、次数、成功率、状态计数、平均/最大耗时和最后一次有界结果摘要。变化和异常也计入同一窗口，不提前结束小时窗口；到期由调度循环冲刷，正常停止强制冲刷，进程异常退出可能丢失未冲刷的内存统计。日志故障不得重跑业务；聚合写入失败保留窗口，仍尝试写当次异常。

拓展/感知的无变化证据只来自清单声明的 `input_file` 文件字节及清单状态；单独 `recent_update` 采集时间不算变化。声明缺失、越界、链接、数据超过 1 MiB 或读取失败均按未知变化处理，不以 `updated` 名称代替证据。这个判定不扫描模块任意文件；链接判断复用附件路径检查，旧 Python 没有 `Path.is_junction` 时仍检查 Windows reparse 属性。
未激活的网关状态模块保持业务正文稳定，检查时间保留在清单与运行诊断，不每30秒将心跳写成业务变化；激活、停用、健康或真实业务内容变化仍正常记录。

结构化日志保留期采用环境变量 `KEMO_LOG_RETENTION_DAYS` → 实例 `cron.log_retention_days` → 代码兜底 90 天；仓库配置为 30 天，0 表示不自动清理。既有 `cron.history_retention_days=7` 控制定时任务历史会话，不能用于控制日志。

RuntimeHost 将 `perception_update` 和 `expand_update` 交给独立采集进程（`cron/collector.py`），主调度器排除这两个 action，采集进程不派发用户对话。两条采集调度各自持有跨进程租约，慢拓展不会占住感知调度；感知默认5秒，拓展默认30秒。同一拓展根下互不依赖的模块最多4个并行，合并结果保持名称排序，单模块仍使用可取消的隔离进程。

拓展周期优先采用 `cron.task_cron_system.expand_update.interval_seconds`；仅新键缺失时兼容旧 `task_cron_system.expand_update_rate`，非法旧值回退30秒，新键非法则报配置错误。采集进程每2秒检查全局配置并校准任务周期。模块自身耗时仍可能延迟同类下一轮，不能把5秒配置声称为所有模块的时限保证。

主宿主监护器每秒检查采集进程身份，死亡后以至少5秒的启动间隔恢复。宿主异常退出不结束已脱离的采集进程；新宿主复用同根存活进程。正常关闭用 token 请求退出，仍活着时保留真实状态与租约；超时明确报告未退出。`runtime/collector-status.json` 记录 PID、启动标识和心跳，读取状态须核验操作系统身份，不能只信 PID。采集只写模块快照，不启动或迁移 WebSocket 服务，现有端点、鉴权、消息帧和心跳契约保持原实现。

### 定时任务历史对话生命周期

`exec_mode=agent` 的任务使用 `background:cron:<task_id>` 作为独立历史来源。每次执行结束时，历史会话登记 `cron_finished_at`；全局 `cron.history_retention_days` 控制从这次结束时间开始的保留期，默认 7 天，范围 0–3650，`0` 表示永久保留。该字段只能写在 `config/global_config.yaml`，旧用户配置中的同名值不会覆盖全局策略。

RuntimeHost 的 Maintenance 每 5 分钟读取一次全局配置，并按用户最多清理 100 个已到期会话。到期边界按 UTC 实时时长计算，恰好达到保留期即可清理；旧会话没有 `cron_finished_at` 时，保守使用会话最近更新时间。无效或无法解析的时间不会触发删除。关闭 `runtime_host.enable_background_scheduler` 时，定时任务和此维护清理都会暂停。

清理只匹配大小写准确且任务 ID 非空的 `background:cron:<task_id>`：普通 Web/CLI 对话、外部消息、任务计划、其他后台来源以及别的用户均不受影响。每次 agent 定时执行都创建新的逻辑会话，并把任务标题写入历史索引；网页历史抽屉以“定时任务”来源只读打开。运行中或持有维护认领的会话会跳过；候选在会话锁和 SQLite 写事务中再次校验，只将 CardStream 会话标记为 deleted、清除活动绑定并更新代际。RAW 保留，旧历史文件不读取或删除，迟到执行不能重新激活会话。

网页入口位于“配置 → 运行限制 → 调度与超时 → 定时任务历史保留天数”，使用现有全局配置读取和修改 API。缩短天数会在后续扫描中隐藏越过新期限的会话；该接口不提供恢复入口，也不物理删除 RAW、Cron 定义、执行日志、附件、下载文件或消息队列。

### 对话生命周期兜底巡检

RuntimeHost 启动时会在 `cron/task_cron_system/` 对账创建系统任务
`session_lifecycle_sweep`，默认每小时执行一次。任务按用户扫描超过 24 小时未更新的未关闭会话，并补偿 closed 但记忆入队尚未登记成功的会话，
单轮最多处理 50 个；`config/global_config.yaml` 的 `cron.session_idle_close_seconds` 可覆盖闲置阈值，
但不会低于 3600 秒，非法值回退为 24 小时。正在运行、排队、停止中的会话、持有未过期 Web/App 持久 lease
的会话以及无法确认租约状态的会话都会跳过。未关闭候选先登记记忆提取队列，再关闭逻辑会话；closed 补偿候选只补登记队列。
两者都不删除 RAW 卡片，单会话失败会记录并继续处理后续候选。

CLI 使用独立 `source=cli` 会话，在正常结束、交互退出或异常收束时关闭；Cron 主智能体每次任务使用新的独立会话并在结束时执行同样的“记忆提取登记 →
关闭会话”收尾；收尾失败不改变入口或 Cron 任务本身的退出状态。`subagent`、`function` 系统分支不
会伪造主智能体历史会话。

### 创建质量要求

- `prompt` 必须包含目标、输入来源、输出去向和失败时行为。
- 涉及外部发送时明确平台、目标身份和内容，不能依赖模糊的“发给他”。
- 一次任务的时间必须包含 `+08:00`；不能写无时区字符串。
- 重复任务避免过短周期和重复副作用，必要时设计幂等检查。
- 创建后用 `task_time get/list` 核对，不直接编辑磁盘 JSON。
- 每个用户最多保存 100 个定时任务；达到上限后先删除不再需要的定义。
- `task_time history` 或 `get(history_limit>0)` 按用户与任务 ID 的联合索引直接读取最近执行状态和安全错误摘要，不先扫描该用户的其他任务记录。

### 网页管理与执行历史

网页“任务”中的任务计划、定时任务和执行记录三栏都使用独立列表容器，容器头展示栏目说明和总数，卡片区与右侧详情区保持明确分界；三栏均固定每页最多 6 个，并分别维护自己的页码和选中项。任务计划保留后端返回顺序；定时任务按 `next_run_at` 由近到远排列，未排期任务置后；执行记录按最近执行时间由新到旧排列。网页“任务 → 定时任务”支持直接创建、编辑、暂停、恢复、失败后重新启用和删除用户任务，系统任务不进入用户任务中枢。创建与编辑仍调用同一 Web API、`normalize_task` 和 `CronStore` 校验，不能绕过核心 Schema。总览接口仍不回显执行 prompt；用户明确选中自有任务后，详情接口才按需返回经凭据扫描和脱敏的执行内容，系统内置任务的内部 prompt 永不回显。右侧详情同时展示调度规则、生效区间、成功次数、最近/下次运行时间与执行模式。任务计划的右侧详情展示描述、提醒、来源会话、revision，以及每个步骤的说明、依赖、工具参数和已脱敏的结果/错误；执行记录右侧详情保持只读。

“执行记录”使用 `cron_execution_logs` 的真实逐次/聚合记录，不再只把终态任务定义伪装成执行历史；记录可查看状态、耗时、受限结果摘要和错误，但删除任务定义不会删除执行日志。用户任务页只展示任务计划终态和用户自建 Cron 的执行历史；`cron/task_cron_system/` 中的系统维护任务及其执行结果不进入用户层任务中枢。过滤同时覆盖写在 `__system__` 名下的全局记录，以及系统任务按具体用户运行时写入该用户名下的记录。

### 网页清理已完成项目

任务计划、定时任务、执行记录的工具栏分别提供“清理已完成”。计划和定时任务定义只清理
状态为 `completed` 的项目；执行记录清理已完成的计划步骤，以及状态为 `success` 或
`completed` 的用户 Cron 日志。循环任务每次成功执行的日志也可清理，任务定义仍可保持
`enabled` 并继续调度。运行中、待确认、暂停、失败、取消的项目及未完成的任务定义保留。候选覆盖其他分页，
执行记录预览不受任务总览最近 100 条窗口限制；任务计划及其步骤继承当前 `source/session_id`
过滤，定时任务与调度记录仍是当前用户范围，其他用户和系统维护任务不参与。

先 `GET /api/users/{user}/tasks/cleanup?category=plans|crons|executions&source=web&session_id=...`
获取完整标题、ID 和内容版本清单。网页展示可滚动的完整清单，明确范围并等待用户确认，
取消不提交写请求。再 `POST` 同一端点，正文仅接受 `category/source/session_id/items`，
其中 `items` 仅含确认时的 `{id, version}`。后端重新核验候选；新增完成项不自动加入，
预览后变更项跳过，计划 revision 与 Cron 完整快照在各自存储锁内再次复核。
返回 `removed_count/removed/skipped/errors`，逐项失败不阻止其他确认项；网页显示真实数量、
跳过/失败提醒并刷新当前栏目，重置其页码和选中项。

计划清理删除计划定义及所属步骤/修订；Cron 清理删除任务定义但保留独立执行日志。
执行记录清理只持久移出任务中枢列表，不删原始诊断日志、不改计划步骤结果、不删任务定义，
也不影响后续执行。清理标记位于日志库 `task_hub_cleaned_records`，以用户、记录种类、
稳定记录 ID 与执行时间联合区分；刷新或重启不复现旧记录，新执行仍正常展示。
确认窗口必须说明这种列表清理语义，不能宣称是磁盘日志清空。

### Web 创建与编辑输入合同

`POST /api/users/{user}/tasks/crons` 和 `PUT /api/users/{user}/tasks/crons/{task_id}` 在计算下次运行时间前校验请求。未知或只读字段（包括 `user`、`task_id`、`exec_mode`）返回 400；用户身份取自 URL，任务 ID 与执行模式由框架生成。错误类型、空执行内容、同时提交 `time` 和 `times`、与调度类型不兼容的字段同样返回 400，不静默丢弃。

创建只允许 `enabled`（默认）和 `paused`。编辑只允许把状态改为这两项；兼容编辑器原样回传既有运行态或终态，但不得把其他任务改成 `running/completed/failed/cancelled`。未提交状态时保留既有状态。提交非空 `next_run_at` 必须显式带时区，合法偏移统一转为北京时间；无时区字符串返回 400，不套用旧文件迁移时的 UTC 解释规则。

日历时间使用 `HH:MM`。`times`、`weekdays`、`month_days` 必须是非空且元素类型、范围与数量合法的数组；保持既有存储归一化行为，排序并去重后保存。网页表单默认 `03:30`，时间控件精确到分钟，执行内容必填；一次性时间由北京时间控件值附加 `+08:00`，秒数仅补一次。编辑多时刻任务时各时刻均可修改，提交排序后的 `times`。

### 系统任务边界

`cron/task_cron_system/` 属于框架维护，允许可读的系统任务 ID、`exec_mode=system` 和 `action` 字段。感知刷新、全局拓展刷新、记忆巡检等由 RuntimeHost 对账创建。用户任务不得伪装成系统任务；这些系统任务仍保留结构化日志供运行监控与诊断使用，但不会出现在网页用户任务页的定时任务或执行记录中。

---

## 任务计划创建规则

任务计划用于需要多个可验证步骤、依赖关系和中途控制的复杂任务。权威数据位于 `users/<user>/task_plan/task_plans.sqlite3`，由 `PlanStore` 管理；模板 JSON 只用于说明输入结构。

简单的一次性操作不应创建计划。计划创建和复杂重编排必须走 `task_plan` 子智能体；运行中的
`task_plan` 工具还可以查看、列出、修正计划、重试或重置失败步骤、记录步骤结果、批准、暂停、
恢复和取消。所有修改都经过 `PlanStore` 的 revision 校验，不能直接改 SQLite。

### 创建流程

```text
复杂用户需求
  → task_plan 子智能体读取真实工具和技能
  → 生成或编辑结构化计划
  → PlanStore 校验并保存 pending/approved
  → 创建计划的当前主智能体 Run 在本会话边界强制收束
  → 用户批准（或 auto_accept）
  → 前台连续执行或后台逐步执行
  → 每步写回结果，最终 completed/failed/paused/cancelled
```

全局 `task_plan.max_steps` 默认限制为 20。用户配置 `task_plan.auto_accept=false` 时，计划必须等待明确批准。
`auto_accept=true` 时，新计划直接保存为 `approved` 并由正式计划执行链路领取；无论开关状态如何，创建计划的原始主智能体 Run 都不得继续自由执行普通工具，以避免绕过计划状态机或重复执行。

同一 Provider 响应允许混合计划生成与其他工具调用，运行时按返回顺序提交到 `task_plan` 子智能体调用为止，其后调用统一记录为 `not_executed`，不因混批直接判整轮失败。未执行回执不计真实执行、连续失败或副作用去重。若计划创建失败，模型可根据真实失败结果决定后续调用，不自动重放原批次。

创建成功后的强制收束只作用于当前 `user + source + session_id + run_id`，不再发起下一次 Provider 请求。本机制不写入用户级暂停标志，也不会停止同一用户的其他对话空间。

任务计划数据库按用户集中保存，便于任务页统一管理；系统提示词注入则按 `source + session_id` 过滤。A 对话只能看到 A 对话所属的未完成计划，B 对话不会因 A 创建计划而获得其内容或被迫停止。聊天页顶部的活动计划卡同样只允许展示当前有效会话所属的计划：没有选中会话、会话归档已清理或会话已删除时，`overview.active_plan` 必须为 `null`，不能从用户全部计划中挑选一条塞进开始页。计划数据本身仍保留在任务中枢，供用户统一查看、取消或整理，不随会话归档清理而静默删除。
主智能体调用 `task_plan` 工具时同样执行会话归属校验；B 对话即使显式提交 A 的 `plan_id`，也不能查看、批准、暂停、恢复或取消 A 的计划。统一任务页、CLI 管理命令和后台调度器不经过这一模型工具边界，仍可在用户明确操作或系统调度下管理集中存储的计划。

每个主 Provider 请求前，动态尾部按当前 source/session_id 读取 PlanStore 的未完成计划及 revision，显示最新执行状态；新建、取消与完成在下一请求生效。计划不再作为固定 System 段，也不写成历史卡片，不因 VIEW 压缩失效。感知与拓展同时读取各自最新快照；人格、手册和能力清单保持固定前缀，记忆修订独立刷新。其他会话计划不进入本会话尾部，计划字符预算仍适用。
Web/App 发起计划执行时，后端会在把计划迁移到 `running` 之前原子校验请求的 `source + session_id` 与计划归属完全一致；错误客户端不能把 A 的计划挂到 B 对话执行。任务页可以统一查看计划，但执行流仍回到计划原始对话空间。

### 完整 Schema 示例

```json
{
  "schema_version": 1,
  "plan_id": "plan_a1b2c3d4",
  "title": "检查并修复服务启动问题",
  "description": "先收集状态，再定位原因，最后进行受控修复与验证。",
  "user": "alice",
  "source": "web",
  "session_id": "conv_example",
  "status": "pending",
  "auto_accept": false,
  "reminder": "修复涉及重启时先提醒用户",
  "revision": 1,
  "created_at": "2026-07-23T05:00:00+00:00",
  "updated_at": "2026-07-23T05:00:00+00:00",
  "current_step": "step_1",
  "steps": [
    {
      "step_id": "step_1",
      "title": "收集状态",
      "description": "读取服务状态和最近错误，不修改系统。",
      "status": "pending",
      "depends_on": [],
      "tool_name": null,
      "tool_arguments": {},
      "critical": true,
      "result": null,
      "error": null,
      "started_at": "",
      "finished_at": ""
    },
    {
      "step_id": "step_2",
      "title": "执行修复并验证",
      "description": "根据第一步证据实施最小修复并重新验证。",
      "status": "pending",
      "depends_on": ["step_1"],
      "tool_name": null,
      "tool_arguments": {},
      "critical": true,
      "result": null,
      "error": null,
      "started_at": "",
      "finished_at": ""
    }
  ]
}
```

### 字段约束

- `plan_id` 必须为 `plan_` + 8 位小写十六进制。
- `step_id` 必须为 `step_<数字>`，在计划内唯一。
- `title` 与 `description` 必须非空。
- `depends_on` 只能引用同一计划中已存在的步骤，禁止循环依赖。
- `critical` 必须是布尔值。
- `tool_name` 可为空；非空时必须是实际可用工具，且不能是 `task_plan` 或 `task_plan_*` 管理工具。
- `tool_arguments` 必须是对象。
- `tool_arguments` 不得包含密码、Cookie、Authorization、API Key、访问/刷新 Token、私钥或其他 `_token`/`_secret` 字段；计划是持久化、可回溯数据，凭据必须改为环境变量名或受控安全引用。`token_limit` 等非凭据配置不会被误判。
- `revision`、`updated_at` 和运行时间由存储层维护，不应由 UI 用旧副本覆盖。
- 已完成步骤在编辑时受保护，不能通过重写计划抹掉结果。

### 状态

计划状态：`pending`、`approved`、`running`、`paused`、`completed`、`failed`、`cancelled`。

步骤状态：`pending`、`running`、`completed`、`failed`、`skipped`、`cancelled`。读取旧数据时，步骤级 `paused` 会归一为 `pending` 并清空旧执行结果；新写入不接受步骤级 `paused`。执行器取消或生成器关闭会在 finally 中把计划收束为 paused、把当前 running 步骤恢复为 pending。`skipped` 仅用于显式跳过非关键分支，并视为后续依赖已满足。

计划批准后有两种执行形态：

1. Web/App 前台执行：在当前对话中连续运行；每步完成后主智能体调用 `task_plan step_done`，读取返回的 `progress` 和 `next_step` 继续下一步，用户可以看到工具与文本输出。当前会话显式开启长任务模式时，仍处于 `running` 的计划可在单 Run 工具次数上限后跨 Run 继续，保持同一计划与已完成步骤，不重新领取或批准；中间 Run 不触发计划暂停。完整续跑、取消与交接边界见 `long-task-runtime.md`。
2. 后台执行器：一次只运行一个步骤，步骤状态由框架维护；控制提示会明确禁止再次调用 `step_done/step_fail`。

两种形态不能混用步骤写入责任。运行中暂停表示在安全边界停止；执行器取消或生成器关闭会把计划记为 paused 并将当前步骤恢复为 pending，显式恢复后再继续领取；用户 abort 则进入不可继续的 `cancelled` 终态。显式 `skip_step` 只接受 pending 且 `critical=false` 的步骤，不能代替 `revise_remaining` 的物理删除。

### 步骤设计原则

- 每一步只产生一个可验证结果，避免“分析、修改、发布、通知”混在一步。
- 依赖关系表达真实前置条件，不仅是视觉排序。
- `tool_name` 只是建议，执行时仍可根据实际环境修正；不要把不存在的工具写入计划。
- 高风险操作单独成步，并在描述中注明确认点和回滚方式。
- 结果摘要应说明做了什么、证据是什么、还剩几步，不只写“完成”。

### 编辑与并发

普通 `edit` 只允许编辑 `pending`、`approved`、`paused` 或等待修正的 `failed` 计划。
运行中的计划可用 `revise_remaining` 重排、插入或物理删除连续 pending 后缀；已完成、运行中、
失败步骤不得删改，`retry_failed=true` 才允许将 failed 步骤重置为 pending。修正后没有失败步骤
时自动继续，不受 `auto_retry_on_fix` 开关限制；已在 running 的执行器继续按新依赖领取步骤，
暂停的计划恢复为 approved 等待唯一执行器领取。completed/cancelled 计划不能编辑。
`retry_step`/`reset_step` 只能处理 `failed` 或 `cancelled` 步骤，已完成
步骤永远不能修改、删除或重置。每次更新都会增加 `revision`；界面保存前必须基于最新版本，收到
“计划版本已变化”时重新读取并合并，而不是强制覆盖。`retry_step` 可以把暂停计划恢复为
`approved`；`reset_step` 只清理步骤，不改变计划状态。普通 edit/retry_step 仅在 `auto_accept=true`
或用户配置 `task_plan.auto_retry_on_fix=true` 时自动等待执行器领取，否则仍需用户批准。
revision 冲突返回 `plan_revision_conflict`，重新读取后再提交，不用陈旧快照覆盖新计划。运行结束或启动恢复时，
未完成的运行步骤会回收到安全状态。

网页任务计划的 edit/retry 请求必须带当前计划的 `session_id`。后端会拒绝用其他对话空间的
`session_id` 修改或重试计划；任务总览可以跨来源只读查看，但不能借此改变计划归属。

任务总览、执行记录和 revision 列表属于浏览器输出边界。服务层会对旧数据库中的工具参数、结果、
错误和修订备注再次递归脱敏；Authorization、API Key、访问 Token、Bearer、`sk-` 密钥和私钥块
不能通过只读接口返回。这个输出脱敏是持久化前校验的第二道保护，不能用来允许新计划保存凭据。

数据库把计划元数据、步骤和依赖分别保存在 `task_plans`、`task_plan_steps`、`task_plan_dependencies`，并用 `task_plan_revisions` 保存不可改写的修订历史。大型参数、结果和错误通过 `task_plan_revision_blobs` 按计划内 SHA-256 去重，读取时透明还原；旧版明文 JSON 和压缩快照继续兼容。创建、修改、revision 与大型字段引用在同一事务提交，任一步失败都会整体回滚。启动恢复只把 `running` 步骤退回 `pending` 并暂停对应计划。计划运行时没有文件式旁路。

## 取消、独立执行与真实退出（2026-10-25）

- 用户 Cron 有独立有界 worker，按 user/task 去重；额度参考 provider_runtime.max_concurrent_requests，
  实际模型请求仍走共享 Provider 池。系统扫描使用独立 worker，不阻塞用户扫描。
- 用户 worker watchdog 超期设置取消与 timeout 诊断；停止设置 stopped。函数未实际退出前保留
  活动槽位，不把超时伪装成退出。系统 worker 在 stop 超时后仍保留 OS lease，退出才释放。
- 每次领取生成 attempt_id，旧 attempt 不得覆盖新执行终态；执行中取消落 cancelled、
  last_stop_reason 与空 next_run_at，不增加 successful_runs。
- 子任务完成屏障取消超期记录 cancellation_overdue/execution_live 并继续保护会话；
  Python 活线程不能安全强杀，真正硬截止需要可终止的进程隔离，不能靠改状态实现。
- 后台 shell 终态不可复活；worker 领取前重读，晚到写入不得把 interrupted 改回 running。
