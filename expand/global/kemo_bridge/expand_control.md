## 注入层

Kemo Bridge 2.1.0 连接手机工作台与外部 kemo-agent。采集数据只有对端数量、最近活动和近 24 小时异常，不能据此获得管理权限。已获授权的调用方可用 `peer_list` 查看出站目标，`peer_chat` 等待正式答复，或分开提交和续查。

## 操作层

# Kemo Bridge 2.1.0 接入契约

## 公共认证

请本机操作员在控制台注册对端，并通过可信渠道交付接入地址、登记的对端 UUID 及本机为它签发的连接密钥。手机与外部智能体必须分别注册；外部智能体的登记 UUID 取自其自己的桥接控制台。每次 HTTP 请求及 WS 握手都发送：

```http
Authorization: Bearer <peer-secret>
X-Kemo-Peer-Id: <peer-uuid>
```

以 `GET /v1/version`（手机）或 `GET /peer/v1/version`（智能体）核对版本和 `public_url`。智能体分支另外在 `instance_uuid` 返回服务端的本机 UUID；请求头的 `X-Kemo-Peer-Id` 仍是来访实例的 UUID。地址未配置时为 `null`；这不代表服务离线。成功通过身份校验后，响应头回显 `X-Kemo-Peer-Id`、`X-Kemo-Bound-User`、`X-Kemo-Channel`、`X-Kemo-Capabilities`（逗号分隔）。客户端不能指定角色或切换绑定用户。

| HTTP | 错误码 | 含义 |
| --- | --- | --- |
| 401 | `auth_failed` | 密钥无效、已轮换、对端停用或吊销 |
| 403 | `peer_not_registered` | 密钥有效，所报 UUID 未注册 |
| 403 | `identity_mismatch` | 密钥和 UUID 分属不同对端；本机记录泄露告警 |
| 403 | `capability_not_granted` | 路由、方法或通道未授予该能力 |
| 403 | `artifact_not_granted` | 无该文件授权或授权已吊销 |
| 410 | `artifact_gone` | 已授权路径上的文件不可用 |

身份与能力错误以 `{"error":"错误码"}` 返回。WS 握手拒绝使用 4401/4403 及对应 reason；已建立的设备 WS 在下一次处理消息或心跳时复验。轮换后必须同时更新请求与重连凭据。

## 智能体分支：`/peer/v1`

固定能力：`chat`、`status`、`artifact_download`、`artifact_upload`。不提供配置、历史列表、定时任务、任务计划、知识、技能、拓展或设备操作 API。

1. `GET /peer/v1/status` 返回 `{"online":true,"busy":false,"version":"2.1.0"}`。busy 只反映该 peer 当前的桥接对话，不透露本地主人的其他会话。
2. `POST /peer/v1/chat` JSON：`{"session_id":"对端会话号","run_id":"本轮唯一编号","prompt":"请简要回复"}`。`run_id` 可省略；显式值限字母、数字、下划线和连字符。桥接按 peer 隔离这些标识。默认 SSE 只投影 `text_delta.content` 和 `done` 终态；可在 GET 续查时显式请求脱敏过程摘要。新编号会提交新一轮。
3. 收到本机提供的 `grant_id` 后，`POST /peer/v1/artifacts/{grant_id}` 协商元数据；用**同一组身份头** GET 返回的 `download_url`。未配置公开地址时相对当前 URL 使用。支持 `Range: bytes=0-65535`；206 返回实际区间、416 表示不可满足。不要用 `asset_id` 代替 grant。
4. `POST /peer/v1/upload` 使用 multipart：`file` 必填，`filename`、`display_name` 可选。不传目录，文件只写入绑定用户的 `file_upload/`。返回 `file_id`、项目相对 `path`、`size_bytes`。上传不会自动进入对话，也不自动产生下载授权。

对话失败时，终态帧例如 `{"type":"done","status":"failed","code":"upstream_auth_missing","transient":false,"phase":"auth"}`。只有 `failed`、`cancelled`、`interrupted` 附加这三个字段。成功为 `{"type":"done","status":"completed"}`，宿主已提交独立最终正文时另带 `result_available:true`。取消时 `code` 为 `null`、`transient` 为 `false`；接收端与其宿主连接中断时使用 `upstream_stream_incomplete`。

- `code`：`upstream_auth_missing`、`upstream_auth_rejected`、`upstream_unreachable`、`upstream_timeout`、`upstream_http_error`、`upstream_invalid_payload`、`upstream_stream_incomplete` 或 `bridge_internal`。
- `transient`：布尔值，表示故障是否可能是暂时的，不表示可以用新的运行编号自动重发。
- `phase`：`auth`、`connect`、`request`、`stream` 或 `bridge`。不返回上游原始错误内容或本机取证信息。

出站客户端在上述 POST 加 `X-Kemo-Chat-Ack: 1`，只接收首帧 `{"type":"accepted"}`，对话脱离 HTTP 连接继续执行。然后用 `GET /peer/v1/chat?session_id=<原始会话>&after_event=<游标>` 加 `X-Kemo-Run-Id: <原始运行编号>`，从游标之后回放并持续接收新增 SSE；空闲时约每 15 秒发送 `: kemo-keep-alive` 注释。达到分页边界时以 `{"type":"page","after_event":...}` 交付续查游标，未达到边界则等运行终态。游标已读到终点时，`page` 帧可携带 `terminal`。

SSE 中的正文是运行预览，可能包含后来被修正的片段。收到 `result_available:true` 后，用同一组身份头和运行编号调用 `GET /peer/v1/chat/result?session_id=<原始会话>`，取得 `{"final_text":"…"}`。结果不依赖当前 SSE 游标；没有已提交的最终正文时返回 404，不从预览拼凑。路由只读，不会派发任务。

单页最多处理 128 条 journal 事件，含控制帧最多 1 MiB（实际 UTF-8 SSE 字节数）；客户端最多接受 4 MiB。超长正文在新写入时拆为可分别续查的正文帧，原文不截断。若老日志有单帧大到放不进一页，返回 HTTP 413 `peer_event_too_large`，不跳过该帧。GET 只查原 run，不会创建新 run；不存在或已过期返回 404。常规 POST 不加 ACK 头仍持续推送正文与终态。

GET 携带 `X-Kemo-Trace: 1` 且接收方已在该实例卡片启用「允许该实例查看脱敏执行过程」时，才会返回 `reasoning`、`tool_call` 和 `tool_result`。旧绑定也默认不允许。摘要不传上游元数据；会替换常见绝对路径和疑似凭据，工具载荷中的 `content`、`new_text`、`old_text` 裁到 2000 字符。单帧超限则按 UTF-8 SSE 字节预算保留前缀；截断以 `truncated:true` 标记。脱敏不能保证无敏感内容，只向可信对端启用。

最小接入示例（示例变量应从本机操作员安全获取；不要把真实值写入文档或日志）：

```bash
curl -fsS "$BRIDGE_URL/peer/v1/status" \
  -H "Authorization: Bearer $PEER_SECRET" -H "X-Kemo-Peer-Id: $PEER_ID"

curl -fsSN "$BRIDGE_URL/peer/v1/chat" \
  -H "Authorization: Bearer $PEER_SECRET" -H "X-Kemo-Peer-Id: $PEER_ID" \
  -H 'Content-Type: application/json' \
  --data '{"session_id":"bridge-demo","run_id":"bridge-demo-1","prompt":"回复：连接正常。"}'
```

## 手机工作台分支：`/v1`

分层历史、运行用量、会话卡片、历史标签及只读记忆接口的路由和字段见 [手机端接口契约](mobile_api_contract.md)。`GET /v1/status?session_id=…&sections=summary,api,tokens,storage` 可按栏目读取状态，不传会话时不创建会话。这些接口不授予 `/peer/v1` 通道。

- `/chat`、`/guidance`、`/conversations*`、`/runs*` 保留手机工作台的对话、回放、取消、压缩和撤销。重新回复使用 `withdraw-integration`，传入历史卡片的 `integration_id` 作为 `expected_integration_id`，同时校验当前整合总数和原始输入。缺少 ID 或目标已变更时拒绝撤回，不推断替代目标；仅移出对话视图，保留 RAW。WS `/v1/ws?session_id=...` 必须绑定会话；HTTP 对话和 WS 共用从设备绑定 UUID 派生的租约，客户端自报设备 ID 不参与授权。
- `PATCH /v1/conversations/{session_id}` 只改标题。单删与 `POST /v1/conversations/bulk-delete` 只作用于手机对话；批量返回已删 ID、占用跳过数和未处理数。收藏和置顶完全由 App 保存。
- `POST /v1/device-commands` 传 `action`、`arguments`、可选 `ttl_seconds`。只允许 `alarm.create`、`timer.start`、`calendar.event.create`、`todo.create`，进入队列且标记 `confirmation=system_ui`。手机通过 WS 的 `device.command.ack` 回传 `command_id` 与 `status`；提交回执不等于已执行。
- `/cron` 和 `/task_plans` 可管理绑定用户的任务；`GET /v1/cron/{task_id}` 读取任务详情。用户任务返回 `cron_task.prompt`，系统维护任务不回显内部指令。
- `GET /v1/knowledge` 返回根、目录和文件索引；`GET /v1/knowledge/{scope}/preview?path=...` 使用绑定用户的知识库，以相对路径只读预览。Office 文档沿用框架主机 LibreOffice 转 PDF。`GET /v1/knowledge/{scope}/download` 下载原件。只有个人知识库提供 `POST /v1/knowledge/user/change`，支持同目录复制、重命名或移入隐藏回收目录。技能可用 scope、enabled 筛选，仅返回元数据。
- 扩展只读：`GET /v1/expands` 读列表，`GET /v1/expands/data` 或 `GET /v1/expands/{scope}/{name}/data` 读实际注入的 Markdown。未注入则 `data: null`；不读取操作手册、运行状态、面板动作或采集原文作为回退。没有调用或切换拓展的 API。
- `GET /v1/framework/version` 读取框架自己的发布、组件及适配器 API 兼容版本。 `GET /v1/version` 核验手机绑定；`GET /v1/health` 另返回框架是否可达（`upstream`）。
- 感知只读：`GET /v1/senses` 返回已登记来源的信息、健康状态、更新时间、采集间隔、注入计数和实际注入的 Markdown，未注入时 `data: null`；不返回采集原文、配置或面板内容。关闭拓展或感知的注入策略后，相应项目仍在列表中，但不回显待选预览内容。
- `GET /v1/token_usage` 读取已有 CardStream 数据，日期按上海时区且含起止日，未传起止取当天；`group_by=day|session|model`。存量记录没有可信历史模型归属，归入 `unknown`；没有已配置日额度时 `daily_limit: null`。
- `GET/PATCH /v1/reasoning` 读当前模型声明的 `available`，只保存其中的档位到用户配置。如上游无能力声明，列表为空。 `GET/PATCH /v1/config` 脱敏后回显：已设敏感字段为 `"***"`，未设为 `null`，写入只接受整体字符串或清空，不接受占位符、子字段或对象补丁。
- `GET /v1/files` 只列目录文件；`POST /v1/upload` 只落绑定用户上传目录。下载必须先由本机登记 grant，手机在 `GET /v1/artifacts` 列出自己的 grant；`GET /v1/artifacts/{grant_id}` 查元数据、后缀 `/content` 下载。手机可 `POST /v1/artifacts/{grant_id}/revoke` 撤销自己的授权。上传区原件用 `/v1/files/upload/content`；生成区用 `/v1/files/download/grant` 查询自己已有的授权，再按 grant 下载。两个范围均有 `/v1/files/{scope}/preview` 和 `/v1/files/{scope}/change`，对生成文件使用前必须有对应授权。修改仅作用于单个文件；原 `/v1/files/download` 不恢复。

## 本机出站命令

本机 A 调 B：先在 B 登记 **A 的本机 UUID** 并签发密钥。A 在「对外凭据 → 导入出站凭据」填 **B 的桥接 HTTP(S) 基址、B 的 UUID、B 签给 A 的密钥**，无须输入 A 的 UUID。A 自动把自己的 UUID 放入 `X-Kemo-Peer-Id`，把 B 签给它的密钥放入 `Authorization: Bearer …`；反向调用独立配对。新配对换地址不改 `target_id`。旧出站记录继续可读，从原记录点「编辑」补 B 的 UUID，保留原 `target_id` 和运行编号；要求原来登记的来访 UUID 就是当前 A 的 UUID。

出站凭据原子写入私有的 `_workspace_credentials.yaml`。新配对缺省仅授权 `kesepain`，显式空列表不授权任何人。编辑时留空密钥或不传 `allowed_users` 分别保留原值；更换本机 UUID 后，新式配对需重新登记。已有规则不合法时整份文件报错，不悄悄跳过。

以下均经 `expand_call(scope="global", module="kemo_bridge", command=..., params=...)`。地址只由工作台配置，模型不能改写地址、导入密钥或追随 HTTP 重定向。未获准目标与不存在的目标同样返回 `target_not_found`。

| 命令 | 参数与结果 |
| --- | --- |
| `peer_list` | 无参数；返回 `target_id`、`label`、`url` 和新式配对的 `instance_uuid`，不返回密钥。调用目标用 `target_id`。 |
| `peer_status` | 可选 `target_id`；查指定目标或并行查所有获准目标。批量结果按目标分列，每项独立超时或失败。 |
| `peer_chat_submit` | `target_id, session_id, prompt, run_id?, include_trace?`；短触发，只等第一个事件。建议在调用前生成并保存 `run_id`。发送前用尽预算返回 `budget_exhausted_before_sent` 和原编号，可以用同一请求重提；请求可能已发但未收到回执则返回 `state:"unknown"`，只用同一编号续查，不重发。可能已发的同号同请求返回原提交回执；不同 prompt 返回 `run_prompt_conflict`。 |
| `peer_chat_query` | `target_id, run_id, after_event?, include_trace?`（游标首次为 0）；可选 `session_id` 用于核对。单次最多等 12 秒，只返回本次增量；下次传最近一次成功返回的 `after_event`。账本确认尚未发出时返回 `run_not_submitted`，不访问对端；可能已发时，对端 404 不能证明未提交。 |
| `peer_chat_wait` | 根据 `target_id, run_id, after_event?, include_trace?, max_wait_seconds?` 持续续查已提交的任务，不重新派单。 |
| `peer_chat` | 提交并等待，将结果交回原工具调用。宿主仅用模块执行锁保护提交，等待阶段不占锁。默认在外层 `expand_call` 有效超时内等待，`max_wait_seconds` 可进一步缩短；提交和等待共用一个预算。直接运行拓展入口时仍默认 120 秒、最多 600 秒。 |

`include_trace` 是布尔值，默认 `false`。设为 `true` 时发送 `X-Kemo-Trace: 1`；提交仍只收 ACK，尚需续查的回执会在 `next_action.params` 保留 `include_trace:true`。手工构造续查参数时要显式传 `true` 才会继续收到过程摘要，该设置不记入账本。

`peer_chat` 和 `peer_chat_wait` 的 `ok:true` 回执包含 `waited_seconds` 和 `budget_remaining_seconds`。分页、连接超时或临时断流时，从已读游标继续订阅。等到终态或预算耗尽后返回；尚未结束、接单未知或最终正文暂未取到时，`next_action` 带原任务的查询参数。宿主停止等待不等于对端停止执行；宿主重启后需要显式续查，不再提交新任务。

对话回执中，`text` 是本次收到的正文预览，`final_text` 才是已提交的最终正文，`frames` 只计正文与终态。只有收到过程摘要才返回 `trace`，以类型和 SSE ID `seq` 标识。远端失败、取消或中断有 `failure:{code,transient,phase}`；提交前鉴权拒绝也返回失败回执。接单后的读流故障用 `delivery_error`，保留已读游标，不冒充对端执行失败。配置错误等以 `ok:false` 返回。

若 `peer_chat` 已接单但中途查询返回动作错误，不交付本次暂存的正文；错误中的 `run_id` 和 `after_event` 指向最后已交付的位置（首次通常为 0），按它续查可重新读到暂存正文。宿主错误说明也会带上这两个值。

同方向多轮传相同的**原始** `session_id`，每轮换新 `run_id`；续查保持同一编号。会话归属以「对端实例 UUID、来访 UUID、原始会话号」为键，不能由另一名本机用户复用。新式配对发新任务前核对已认证的 `GET /peer/v1/version`；续查可复用同地址的 **24 小时**核验记录，换地址必须重查。身份不一致返回 `remote_identity_changed`，不转交任务或重绑原会话。旧账本有未知归属时保守保留；没有最终正文接口的旧对端仍可续查其正文预览。

本地账本从首次收到对端明确终态起保留回执 **30 天**；以后在新提交时按批次清理。未确认终态的记录（包括 `reserved`、`sent_unknown`、已接单尚未结束、本地断流或鉴权失败）不按年龄清理，清理也不解除会话归属。这个窗口只保证本地去重，不延长对端的回放保留期；过期后也不要复用旧 `run_id` 重提。

接收端成功认证审计对同一 peer 每分钟最多记一次，鉴权和撤销检查仍逐请求进行。每个 run 只记一次 `message_received`；送出非空正文时才记 `message_sent`，也只记一次。`peer_audit` 在 daemon 内分批清理超过 **30 天** 的旧记录，不清理未终态 run 关联的记录。

## 本机登记产物与运行控制

- 由本机控制台或受信任的本机进程登记单个文件。内部请求使用 `POST /internal/artifacts` 和 `X-Kemo-Internal: <session_secret>`；JSON 包含 `peer_id`、`file_path`（绝对路径），可选 `media_kind`、`display_name`、`asset_id`、`created_by_run`。只接受该 peer 用户的 `download/` 或 `file_upload/` 中的普通文件。对端不能发起登记。
- `artifact_grants.file_path` 是下载依据。只要原路径仍有可读文件且授权有效，可在 120 秒后或多天后下载。已过期的模型 `asset_id` 不可再引用；grant 不延长它的寿命，也不删除文件。
- `GET /internal/health` 和 `POST /internal/device-command` 同样校验内部共享头，不能仅凭来源 IP。反代只应公布两条对端分支，不应转发 `/internal`；桥接监听器不挂载管理 API。
- 本地 `expand_call(scope="global", module="kemo_bridge", ...)` 支持上述出站命令，以及 `initialize`、`status`、`start`、`stop`、`deactivate`、`restart` 等运行控制、`device_action`（指定一个已注册的手机，把白名单操作送给它确认）和 `device_action_status`。**该入口没有 peer、密钥或 grant 管理命令。** 管理动作只由宿主授权的内嵌工作台执行。宿主「通用配置」负责运行控制，不再设置单独的控制台访问密钥。
