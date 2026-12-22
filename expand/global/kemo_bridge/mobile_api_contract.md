# 手机端工作台接口契约

本文件是 Android 页面改版前的 Bridge 源码接口契约。上游基线为 Kemo Agent 3.1.0（`dc1a9560`）；基础接入规则以 [接入契约](expand_control.md) 为准。手机和平板共用同一数据合同。本文接口已在 Bridge 源码实现并通过隔离测试，不代表生产部署或 Android 页面已更新。

## 通用规则

- Android 只调用 Bridge `/v1`。沿用 `Authorization: Bearer <peer-secret>` 和 `X-Kemo-Peer-Id`；Bridge 由已验证凭据取得绑定用户。会话路由由 Bridge 固定 `source=app` 并检查会话归属，不接受客户端选择 `user` 或 `source`。账户级用量和记忆不是会话数据，见各自的范围说明。
- 新路由必须通过现有设备能力门；`/peer/v1`、内部服务、设备命令、会话租约、SSE 和断线续接行为不变。Bridge 只调用指定上游接口，不提供任意 URL 代理。新增响应不包含凭据、宿主绝对路径、原始 Provider 状态或堆栈。
- JSON 使用 `snake_case`。成功返回各路由的原有或明确约定的对象，不额外套一层 `data`。`[]` 表示成功查询但无记录；`null` 表示明确无值；未请求的栏目不返回，不能当作零。未知状态可原样保留或显示「未知」，不得当作成功。
- 承接现有 HTTP 状态：`401/403` 属于认证或权限问题，`404` 用于范围内记录不存在或不可读，`409` 表示目标变化或会话运行中等冲突，`422` 表示请求结构不合约，`502/503` 表示上游或服务不可用。新增路由对未知枚举、矛盾游标、越界参数返回 `422`；沿用现有 Bridge 错误格式，不把上游正文转成客户端提示。
- 分页缓存按实例、绑定账号、会话及查询条件隔离；切换账号时旧请求结果不得覆盖新账号。所有新增私有详情响应使用 `Cache-Control: private, no-store`。

## 第一批：撤回、历史、用量与定时执行

### 1. 撤回并重新发送（Bridge 已有，Android 待对齐）

`POST /v1/conversations/{session_id}/withdraw-integration`，能力 `chat`。

```json
{
  "expected_integration_id": "int_example",
  "expected_integration_count": 3,
  "prompt": "这是原始输入，保持原样",
  "uploaded_files": ["example.png"],
  "upload_checksums": {"example.png": "<上传回执的 SHA-256>"}
}
```

- `expected_integration_id` 必填，取服务器返回的目标轮次 ID，最长 256；`expected_integration_count` 必填正整数，取 `pagination.integration_count`，不是 UI 可见条数。`prompt` 必填、最长 1,000,000 字符，必须是该轮原始输入；只有原始输入有附件时才允许空正文。
- `uploaded_files` 和 `upload_checksums` 可省略，默认 `[]`、`{}`，各最多 20 条。使用准备重发的绑定用户上传区相对路径及对应校验值；不得把展示文件名、生成区或外部原件当作可重发附件。附件不可用时提示重新选择，不做静默的仅文本重发。
- 成功返回 `session_id`、`integration_id`、`integration_count`、`withdrawn: true`、`raw_preserved: true`、`prompt`、`content`（原输入内容；不是上传授权）。撤回只移除前台活动内容，不删 RAW，也不会启动新一轮。收到成功回执后才用现有聊天接口重发；重发失败保留稿件，不再重复撤回。
- `409` 时刷新历史并保留稿件，不自动选择另一轮。缺 ID 的旧请求会被拒绝，不恢复按轮数猜测目标的行为。

上游：[会话路由](../../../web/routes/sessions.py#L253)、[会话服务](../../../web/services/sessions.py#L481)；当前 [Bridge 请求模型](app.py#L161)。

### 2. 分层历史（扩展已有读取路由）

`GET /v1/conversations/{session_id}/messages`，能力 `chat`；上游 `GET /api/users/{user}/sessions/{session_id}/history`。`limit` 为 1–100；`raw` 保留当前默认 100，新增视图默认 20、`tool` 固定读单条。视图以查询参数区分，不新增三套会话地址。

| `view` | 参数 | 数据与分页 |
| --- | --- | --- |
| `raw`（默认） | `before?` | 保持现有 RAW 读法与响应，不作为新页面的默认历史数据源。 |
| `turns` | `before?` | `before` 为轮次序号。以 `integrations`、`cards` 和 `messages` 表示当前页轮次、输入和回复；使用 `pagination.has_more_before`、`next_before`，不拿卡片数量或 `seq` 当轮次游标。 |
| `process` | `integration_id`；`before?` 或 `after?`（互斥） | 只查一轮过程，游标单位为卡片 `seq`。按服务端顺序呈现思考、临时正文、工具和引导；用 `has_more_before`、`has_more_after` 判断是否可翻页，用 `first_seq` 读更早、`last_seq` 读后续。 |
| `tool` | `integration_id`、`tool_seq` | 单个工具详情，无分页。`tool_seq` 取过程卡 `tool.detail_seq`，不能拿列表展示位置 `card.seq` 替代。 |

- 非 RAW 响应保留页面所需的 `session_id`、`state`、`cards`、`messages`、`integrations`、`pagination`，不返回当前页以外的 `user_messages` 全量索引或 RAW 过程备份。卡片标识用 `card_id`，轮次标识用 `integration_id`，以 `card.seq` 保持过程顺序。`view` 和游标单位必须一起保存。
- 完成轮的 `integrations[].has_process` 表示有可展开的过程；`final_seq` 标识确实存在的正式正文。短异常轮、运行中轮或计划轮可能直接带过程卡，不一定有折叠锚点。临时正文不伪装成正式回复，同一张卡从分页或运行快照合并时去重。
- 过程层只返回工具摘要和 `detail_seq`，参数／结果正文单独读；文件、产物仍走现有上传区与 grant 审核链路。不存在于当前会话的轮次或工具目标不跨会话查询。
- 按需历史只负责历史读模型；当前轮继续走已有 SSE／运行快照。不要为展开一张旧卡重新加载整个会话，也不要让前插历史改变当前阅读锚点。

上游：[历史路由](../../../web/routes/sessions.py#L275)、[分页与工具详情](../../../web/services/history_layers.py)。

### 3. Token 用量与按栏目运行状态

**新增 `GET /v1/runtime/tokens`**，能力 `token_usage`。调用上游同名用户级路由，不在 Bridge 直接读数据库重算。

- `period=today|7d|30d|year|all`，默认 `today`，按 `Asia/Shanghai` 划分；`year` 是近 365 天，不是自然年。`dimension=session|turn|agent|task|tool|call|model|purpose|request`，默认 `session`。`page` 默认 1（1–10,000,000），`page_size` 默认 15（1–100）。
- 可选下钻参数为 `session`、`turn`、`agent`、`task`、`tool`、`call`、`model`、`purpose`，取上一层记录的维度 ID，不用标题代替。`session` 是上游返回的统计键，不是聊天 URL 的 `session_id`，也不能用于授权。账户统计包含框架为绑定用户已计量的会话及后台用量；非 App 来源记录可以计入用量，不能因此打开其聊天正文。
- 返回 `tokens`、`rows`、`period`、`dimension`、`page`、`page_size`、`more`、`retention_days`。`tokens` 包含 `sent_tokens`、`received_tokens`、`cached_tokens`、`total_tokens`、`cache_rate`、`request_count`、`estimated`、`timezone`；图表使用 `unit`、`labels`、`trend` 与对应的 `hourly` 数组。`hourly` 是上游字段名，分桶单位以 `unit` 为准，不是每个周期都按小时。明细行含 `id`、`last_seen`、`tool_count`、`reasoning_tokens`、`estimated_count`、`unknown_count`、`cache_base` 和上述计数；有关联时才有 `source`、`session_id`、`title`。缓存比例用服务器给出的 0–100 数值，不做百分位重复换算。
- `more: true` 时发下一页。筛选改变应从第一页开始；新画面不切回旧 `/v1/token_usage` 并混合两种统计。旧路由保持不变，不作为改版的数据源。

**扩展 `GET /v1/status?session_id=…&sections=…`**，能力 `status`。不传 `sections` 时保持现有响应。传参时允许 `summary,api,tokens,storage` 的逗号分隔组合，返回 `resolved_session_id` 和 `runtime`；`runtime` 含 `included_sections`、`generated_at` 与请求的字段，分别为 `context`、脱敏 `api`、聚合 `tokens`、用户侧 `storage`。此模式只使用显式 `session_id`，不读取或创建活动会话，也不请求额外 `overview`；连接状态继续走 `/v1/health`。

- `summary` 返回 `context.available`；会话上下文可读时同时返回 `used_tokens`、`max_tokens`、`percent`、`compression_threshold`、`cards_active`、`last_seq`、`integration_count`、`active_integrations`、`view_epoch` 和框架提供的 `context_snapshot`（例如系统提示词、工具定义、对话、摘要、模型窗口与输入预算的分项）。有当前会话时须显式传 `session_id`；省略时 `resolved_session_id: null`，上下文只有 `available: false`，查询不会创建会话或续约。输入框上下文占用只读这部分，不从账户用量相加得到。`api` 只给 `type`、`model`、`thinking_effort`、`configured`，不返回 Provider 地址和凭据。
- `storage` 仅返回绑定用户数据库的 `key`、`state`、`main_bytes`、`wal_bytes`。去掉宿主级 `logs`、磁盘／进程指标及含宿主项的总计；缺失或不可用不显示成 0。没有活动会话时，`api`、`tokens`、`storage` 仍可按绑定用户读取。

上游：[状态及用量参数](../../../web/routes/sessions.py#L354)、[用量分桶](../../../run/cards/usage_report.py#L24)、[存储投影](../../../web/services/storage_status.py#L36)。

**输入框指标口径**：与 Web 的 [contextUsage](../../../web/frontend/src/utils/contextUsage.ts) 一致，用 `runtime.context.context_snapshot.total_tokens` 除以模型声明窗口（`context_window_source=model`），否则优先显式输入上限（`input_limit_source=max_input_tokens`），最后使用配置容量 `capacity_tokens`。不要将外层按输入预算计算的 `context.percent` 当作窗口占比。快照只投影计量、限制与策略状态，不含提示词正文、策略原因和运行 ID。会话缓存命中率仍从同一会话的既有全量状态 `overview.context.usage.cache_hit_rate` 或流事件 `session_cache_hit_rate` 取 0–1 比值，不使用账户报表的 `cache_rate`（0–100）代替；无数据展示「—」。

### 4. 定时任务详情与执行记录（已有，无需新增 Bridge 路由）

`GET /v1/cron` 读列表，`GET /v1/cron/{task_id}` 读 `{user, cron_task}`，能力 `cron`。

- 任务名称、计划时间、当前状态用 `cron_task`；用户任务正文用 `cron_task.prompt`。系统任务不返回内部提示词。最近执行用 `cron_task.occurrences`，不要把任务配置或调度状态当成已执行的回执。
- `occurrences[]` 为 `{occurrence_id, latest_at, attempts}`，由近 50 条尝试记录聚合，组按最新时间倒序，组内尝试按序号升序。`attempts[]` 使用 `id`、`executed_at`、`status`、`duration_ms`，有记录时使用 `attempt_id`、`run_attempt`、`next_retry_at`、`failure_category`、`failure_code`、`attempt_status`。老记录可能无 `occurrence_id`，用尝试 `id` 区分组。
- 新页面只读，不接启停、补跑、编辑或删除；`occurrences: []` 表示无可展示执行记录。

上游：[定时任务详情读取](../../../web/services/tasks.py#L739)、[执行记录聚合](../../../cron/history.py#L30)。

## 第二批：可独立接入的模块

以下模块可以独立接入页面。除「回答待确认问题」外，本批不开放配置或历史写入。

| Bridge 路由及能力 | 请求与响应 |
| --- | --- |
| `GET /v1/conversations/{session_id}/summary-card` · `chat` | 不带额外参数。返回 `{session_id, source, has_summary, summary, context_stats}`；无摘要时 `summary: null`。显示框架的会话压缩摘要，不替换聊天正文。 |
| `GET /v1/conversations/{session_id}/todo` · `chat` | `integration_id?`（最长 128），不传取当前或最近一轮。返回 `{board}`；无清单为 `null`，有清单时原样保留 `integration_id`、`run_id`、`revision`、`goal`、`items`、`run_status`、`finished`、`waiting_for_guidance` 和框架结束原因。与手机系统待办分开。 |
| `GET /v1/conversations/{session_id}/decisions`、`POST /v1/conversations/{session_id}/decisions/{decision_id}/answer` · `chat` | 查询回 `{session_id, source, enabled, revision, decisions}`；单项保留 `decision_id`、`integration_id`、`title`、`question`、`options`、`mode`、`status`、`created_at`、`expires_at`、`answer`、`resolution`。回答请求只允许 `option_id`（最长 80）或非空 `text`（最长 8000）二选一，成功回 `{decision}`。重入页面、断线恢复或提交冲突后以查询结果为准，不自动重提。 |
| 扩展 `GET /v1/conversations`，新增 `GET /v1/history/tags` · `chat` | 会话列表新增 `archive_date=YYYY-MM-DD`、单个正整数 `tag_id`；沿用 `query`、`limit`、`before`、`next_cursor`、`has_more`。标签列表 `query?`（最长 160）、`limit`（1–200，默认 100）、`offset`（0–1,000,000，默认 0），回 `{tags, total, offset, next_offset, has_more}`。`tags[]` 提供 `id`、`name`；不显示网页版跨来源的 `archive_count`。本批只筛选已有标签，不提供写标签；收藏、置顶仍只在 App 本地生效。 |
| `GET /v1/memory/summary`、`POST /v1/memory/summary`、`GET /v1/memory/item`、`GET /v1/memory/sources` · 新增设备能力 `memory_read` | 默认列表用 GET，正文搜索用 POST `{query}`（最长 4000）；回 `{user, summary, items}`，列表只给条目摘要。详情用 `tier`、`filename` 查询当前有效条目；正文只在用户点开时读取。来源用 `memory_ref`（最长 180）、`archive_id?`（最长 4096）、`limit`（1–50，默认 20）、`offset`（0–1,000,000，默认 0），回 `memory_ref`、`status`、`has_sources`、`total_archives`、`archives`、`next_offset`；选择 `archive_id` 后，`offset` 用于该归档的卡片翻页，并读取其 `next_card_offset`。来源可能不是 App；只显示溯源元数据，不凭来源 ID 开跨渠道历史。不要开放通用目录写入、重要记忆重建或删除。 |
| 扩展 `GET /v1/models?refresh=…` · `config` | Kemo 协议保持现有 `/provider/models` 转发；Chat 协议时由框架读取已保存的 `/provider/chat-models`，响应统一至少有 `protocol`、`data`。不接受手机指定 Provider 发现地址；`/v1/models/capabilities?model=…` 仍按已保存协议和框架真实能力判断，不能给 Chat 协议虚构动态思考档位。 |

上游：[会话摘要、Todo 与历史标签](../../../web/routes/sessions.py)、[确认问题](../../../web/routes/decisions.py)、[记忆与模型](../../../web/routes/settings.py)。

## 暂不开放

- **缩略图与外部原始媒体分开。** 上传区可以后续新增按回执校验的缩略图；生成区必须再查当前设备的文件 grant。Web `native-media` 的原件回执现固定读取 `web` 会话，在框架支持按真实 App 会话、轮次、工具回执校验前，不定义手机原件路由。不接受任意文件路径或绕开 grant 的降级逻辑。
- 任务计划／定时任务写入、任务清理、Shell 控制、子智能体控制、能力市场安装、全局配置与管理接口不纳入本轮。任务计划只读继续使用按当前会话限定的 `/v1/task_plans`。

## 实装验收点

1. 双账号、跨渠道和伪造会话／轮次 ID 无法扩大读取范围；`/peer/v1` 不会获得设备路由能力。
2. 两轮输入文字相同、附件缺失、会话仍运行或已压缩时不能撤回错轮；冲突不自动重发，撤回后 RAW 仍可在框架原有审计链路读取。
3. 历史跨页顺序稳定，长工具返回值不进入过程列表；临时正文不变成正式正文，退出并重入聊天仍由已有运行快照恢复。
4. 同一绑定用户、相同范围的手机用量与 Web 用量一致；状态栏目缺失与真实 0 可区分；定时任务正文与执行回执各自正确显示。
5. 新增 Android 页面只消费这里约定的公开字段。先用隔离框架与 Bridge 对照响应，再用手机／平板验证；不以请求成功代替数据与权限验证。
