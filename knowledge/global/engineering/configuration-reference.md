# 配置参考功能说明

本文集中说明 `kemo.yaml` 环境变量、部署级 `global_config.yaml` 和用户级 `user_config.yaml`。配置的默认值、字段校验和实际生效范围以当前加载器和配置 Schema 为准。

这三类文件均使用 YAML，支持缩进、列表与 `#` 注释。根配置 `kemo.yaml` 使用扁平的环境变量映射；全局和用户配置按节嵌套，布尔值写为 `true`/`false`，数字可直接填写。Web 设置保存或更新器合并配置时会重新序列化 YAML，手写注释不会保留。

## interactive_decisions.enabled — 交互式决策

在 `users/<name>/user_config.yaml` 中设置：

```yaml
interactive_decisions:
  enabled: false
```

默认关闭，必须为布尔值；属于用户专属段，不继承全局同名节。
网页“设置 → 运行限制 → 交互式决策”可修改并保存，无需重启。
启用后，获准的主智能体可以调用 `user_decision` 创建等待式或异步问题。
用户可选择预设方案或填写自定义回复；30 分钟未答自动关闭，模型收到明确超时结果后自主继续。
超时不预选推荐项，也不把沉默当作授权。
关闭开关会关闭当前未回答问题；后续运行不再注册该工具。
子智能体向主智能体报告问题，由主智能体统一提问。工具参数见 `plugins/user_decision/SKILL.md`。

## web_ui.language — 用户网页语言

在 `users/<name>/user_config.yaml` 中配置：

```yaml
web_ui:
  language: zh-CN
```

支持 `zh-CN`（简体中文）、`en`（英语）、`es`（西班牙语）、`fr`（法语）、
`de`（德语）、`pt-BR`（巴西葡萄牙语）、`ru`（俄语）、`ja`（日语）、
`ko`（韩语），共九种。未配置默认 `zh-CN`。
配置节必须是对象，语言必须是上述代码字符串；无效值在配置加载或 API 保存时拒绝，
保存失败不覆盖原文件。`web_ui` 是用户专属段，不继承全局同名节。

阿拉伯语 `ar` 已移除。已有用户文件中的 `ar` 在运行时加载和偏好读取时回退为
`zh-CN`，浏览器旧缓存也回退中文并恢复从左向右布局；读取不改写磁盘文件。
旧值不阻碍其他配置字段保存，但 API 显式提交 `web_ui.language: "ar"` 会被拒绝；
选择任一受支持语言后，新的有效代码正常覆盖旧值。其他无效值仍按原规则拒绝。

网页“配置 → 外观与主题 → 网页语言”立即切换并单独保存该字段，无需重启。
仅改变网页第一方界面文案，不翻译用户数据、不控制智能体回复语言；
未收录的 UI 文案保留中文。主题和字号继续存于独立的 `web_preferences.json`；
语言不能通过 `PATCH preferences` 或全局配置 API 保存。

## web_ui.background — 用户网页背景

配置唯一存于 `users/<name>/user_config.yaml`，与 `web_ui.language` 并列：

```yaml
web_ui:
  background:
    enabled: false
    overlay_opacity: 0.65
    blur: 0
    ui_opacity: 0.94
    ui_blur: 0
```

| 字段 | 默认值 | 合同 |
|------|--------|------|
| `enabled` | `false` | 布尔值；关闭不删除媒体 |
| `overlay_opacity` | `0.65` | 0～1 的有限数值，值越大主题遮罩越强 |
| `blur` | `0` | 0～20 的整数，单位为 CSS px |
| `ui_opacity` | `0.94` | 0～1 的有限数值，前景 UI 底色不透明度；网页滑块显示 `(1−值)×100%` 透明度，0% 不透明 |
| `ui_blur` | `0` | 0～30 的整数，UI 面板背后毛玻璃模糊，单位 CSS px，不模糊文字 |

旧配置缺少 UI 两项时使用默认值，不在读取时写回。UI 透明度与毛玻璃在同一背景卡片，启用可用背景时生效。
背景段必须为对象，不接受额外字段，尤其不能填写任意文件路径或 URL。无效值在运行配置
加载和 API 保存前拒绝；只保存背景字段，不改写 Provider、语言、主题、字号及其他草稿。
缺少配置或缺少可用媒体时仍显示原主题。媒体固定读取当前用户根目录的 `background.*`；
格式、上限、安全读取、手工替换和前端视频降级详见 `knowledge/global/web/frontend-conventions.md` 的“用户网页背景”。
网页上传仅替换媒体文件，不擅自启用；清除媒体不改写显示参数。
`web_ui` 不继承全局同名节，背景不能通过全局配置或 `PATCH preferences` 保存；
`GET preferences` 可返回生效背景参数，但不在 `web_preferences.json` 建立第二份配置真值。

## 网页配置入口

Web 的“配置”按作用域显示“全局”和“用户”标记。全局自动记忆注入总开关和上下文预算
在“记忆与上下文”；同页的记忆模式、分类注入开关和各层注入数量保存到当前用户。
记忆模式可选择继承全局；临时重要记忆的来源校验与是否允许带提示注入分别判断。
Provider 密钥环境变量在“模型与 Provider”，插件操作权限在“权限边界”。

“高级配置”提供其余全局运行参数的编辑入口，包括媒体 asset_id 存活秒数。
记忆晋升路径和存储版本属于只读字段，已废弃字段不再显示。
高级配置仅 PATCH 修改字段；显式 null 的临时记忆有效期和晋升阈值按运行时语义保存，
不会被误当成删除配置。调度、消息工作线程和网页连接心跳等进程参数保存后需要重启。

## `kemo.yaml` 环境变量参数说明

项目根目录 `kemo.yaml` 保存本机启动参数和密钥兜底；无密钥模板为 `kemo.yaml.example`。文件使用 YAML 映射，例如 `OPENAI_API_KEY: "..."`。建议将值写成引号包裹的字符串，避免数字、布尔值被 YAML 转成其他类型；空行与 `#` 注释可正常使用。

### 加载与优先级

- 已存在于进程环境中的变量默认优先，`kemo.yaml` 不覆盖它。
- Provider 密钥优先级：`user_config.yaml → provider.api_key` > `provider.api_key_env` 指向的环境变量 > 类型默认环境变量。
- Provider 模型优先级：`provider.model` > `KEMO_MODEL`/`OPENAI_MODEL`。
- Provider 地址优先级：`provider.base_url` > 环境变量 > 内置默认地址。
- Web 地址优先级：启动命令显式参数 > `WEB_HOST`/`WEB_PORT` > 内置默认值。

根目录 `kemo.yaml` 影响框架进程、Provider 和框架自带工具。为避免 Provider/Web 密钥泄漏或同名占位值污染，Expand 与 Sense 的目录模块不会继承整套框架环境；它们使用运行所需的基础系统变量，并从各自模块目录的私有 `.env` 读取模块专用配置。修改任何已经载入的环境配置后，已启动的 RuntimeHost 通常需要重启才能完整生效。

### Provider

| 变量 | 适用模式 | 默认/说明 |
|------|----------|-----------|
| `KEMO_API_KEY` | `provider.type=kemo` | Kemo 网关密钥兜底 |
| `KEMO_BASE_URL` | kemo | 默认 `http://127.0.0.1:8741`，填写协议根地址，不要求 `/v1` |
| `KEMO_MODEL` | kemo | 仅当用户配置 `provider.model` 为空时使用 |
| `OPENAI_API_KEY` | `provider.type=chat` | Chat Completions 兼容密钥兜底 |
| `OPENAI_BASE_URL` | chat | 默认 `https://api.openai.com/v1`；裸根地址沿用 `/v1` 默认，自定义 API 前缀、完整路径及查询参数保留 |
| `OPENAI_MODEL` | chat | 仅当用户配置 `provider.model` 为空时使用 |

`provider.api_key_env` 仅允许 `KEMO_API_KEY`、`OPENAI_API_KEY`、
`DEEPSEEK_API_KEY`、`ANTHROPIC_API_KEY` 四个显式常量；留空仍按 Provider 类型选择默认变量。
即使配置了内联 `api_key`，不允许的变量名也会在加载/运行配置解析时抛出 `ConfigError`，
且不会读取该变量。旧自定义别名（例如 `MY_TEAM_API_KEY`）须由管理员将 **Provider 密钥**
迁移到允许变量并更新配置；不要迁移其他服务 Token，不在报错、日志或文档中记录真实值。

### Provider 地址

`provider.base_url`（含环境变量兜底）支持有效的 HTTP 和 HTTPS URL，可直接使用
公网域名、局域网地址、IPv4 或 IPv6，不需要配置主机白名单。拒绝 URL 用户名/密码、
无效端口、反斜线及原始空白/控制字符；合法自定义 API 路径和 query 保留，
Chat 裸根地址仍补 `/v1`。旧版 `provider_security` 节不再参与运行配置，保存配置时会清除。
全局 `provider` 仍不作为用户 Provider 路由兜底。

加载用户 `provider` 段时产生 `provider_config_override` 事件，成功/校验拒绝分别标为
`success`/`failed`；仅保留事件名与状态，不记录密钥、URL、query 或配置正文。
使用既有有界进程内诊断通道（最多 2048 条、1 小时 TTL），不是持久审计账本。
缺少密钥或模型时仍允许先编辑草稿；密钥别名和显式地址先执行校验，
实际环境兜底地址在 `provider_runtime_config` 解析时再次校验，不改变凭据/模型优先级。
Kemo 模型目录声明的能力接口仍须与配置的网关同源，避免将网关凭据发送到其他地址。
网页每 240 秒刷新当前 Kemo 模型的能力声明，并在读取完成后刷新当前会话概览；
网页能力缓存按用户、模型和网关地址隔离，同一模型切换到其他网关时重新读取。
显式刷新会同时更新模型目录与能力接口，状态数值由后端按当前声明计算；
仅输出上限变化或容量声明被移除时，同样刷新概览。

### 网络代理

| 变量 | 说明 |
|------|------|
| `HTTP_PROXY` | HTTP 请求代理地址；留空直连 |
| `HTTPS_PROXY` | HTTPS 请求代理地址；留空直连 |

Provider 可使用根目录代理配置。隔离运行的 Expand/Sense 模块如需代理，应在模块自己的 `.env` 中配置。TLS 证书验证使用系统安全策略，不支持通过环境变量关闭验证。

### 工具插件

| 变量 | 说明 |
|------|------|
| `TAVILY_API_KEY` | `web_search` 使用的 Tavily 密钥；工具始终可被发现，为空时调用会返回配置引导且不会发起网络请求，配置后需重启智能体 |

其他热插拔模块可以定义自己的环境变量，但必须使用清晰、避免冲突的前缀，并在模块文档中说明。Expand/Sense 的密钥和代理应放在对应模块目录中由 Git 忽略的 `.env`，不能依赖根目录 Provider `kemo.yaml` 的隐式继承。平台 Token 不应写入 `message.json`、知识库、技能或日志。

### Web 服务

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `WEB_HOST` | `127.0.0.1` | 监听地址；`0.0.0.0` 会暴露到可达网络 |
| `WEB_PORT` | `1357` | 1–65535；端口冲突时启动器可继续探测后续端口 |
| `WEB_ACCESS_TOKEN` | 空 | 非空时启用 Token 登录；登录页通过 `POST /api/auth/token` 的请求体提交，不放入 URL |
| `WEB_USERNAME` | 空 | Web 页面登录用户名，与内部 `users/<name>` 无关 |
| `WEB_ACCOUNTS_FILE` | 空 | 可选[成员账号 YAML](../web/web-accounts.md)，与实例用户名密码互斥；绑定已有档案，显式指定主人，重启生效 |
| `WEB_PASSWORD` | 空 | Web 页面登录密码，必须与 `WEB_USERNAME` 同时设置或同时留空 |
| `WEB_SESSION_SECRET` | 启动时随机生成 | 签名会话密钥；多进程或需要重启后保持登录时应显式设置强随机值 |
| `WEB_SESSION_COOKIE_NAME` | `kemo_agent_session` | Session Cookie 名称；同域多实例应使用不同名称 |
| `WEB_SESSION_COOKIE_SECURE` | `false` | 公网 HTTPS 部署应设为 `true`，为 Session Cookie 添加 `Secure`；本机纯 HTTP 保持 `false` |
| `WEB_AUTH_IP_MAX_FAILURES` | `0` | 单个 IP 在同一认证阶段允许的失败次数；个人模式留空或 `0` 表示不限次数，成员模式此时为 8 次 |
| `WEB_AUTH_IP_WINDOW_SECONDS` | `600` | 失败次数统计窗口，单位秒，必须大于 `0` |
| `WEB_AUTH_IP_LOCK_SECONDS` | `900` | 达到失败上限后的锁定时间，单位秒，必须大于 `0` |
| `WEB_ALLOWED_HOSTS` | 空 | 额外允许的主机名或 IP，逗号分隔，不带端口。默认允许 localhost、回环地址；启用认证时也允许实际服务地址。单独的 `*` 仅关闭 Host 白名单，启动日志、健康状态和设置页均会提示 |
| `WEB_ALLOWED_ORIGINS` | 空 | 额外允许的完整来源（协议、主机及可选端口），逗号分隔。默认写请求如带 Origin 必须同源；浏览器明确标为 cross-site 的写请求仍拒绝 |
| `WEB_MAX_JSON_BODY_BYTES` | `2097152` | 普通请求体字节上限，按实际接收量检查；受支持的 multipart 上传按各业务限制另计 |
| `WEB_AUTH_IP_MAX_KEYS` | `10000` | 认证限流启用时 IP 与认证阶段组合的容量。定期按需回收过期项，容量满时新键返回 429，不挤掉有效锁定 |
| `WEB_AUTH_TRUSTED_PROXIES` | 空 | 可信反向代理 IP/CIDR，逗号分隔；认证限流及免认证本机访问校验共用，只有可信代理可提供来源 IP |
| `KEMO_LOG_RETENTION_DAYS` | 未设置 | 优先覆盖实例 `cron.log_retention_days`（仓库为 30 天）；两者缺失/无效时兜底 90 天。Cron 与外部消息 SQLite 结构化日志共用；`0` 表示不自动清理 |

认证流程按配置确定：只配置 Token 时验证 Token 后进入；只配置用户名密码时登录后进入；两者同时配置时必须先验证 Token，再验证用户名和密码，不能任选其一。双重认证的 Token 中间状态有效 5 分钟，完整签名会话默认有效 2 小时。

失败限制按“客户端 IP + 认证阶段”分别统计 Token 和用户名密码。达到上限时接口返回 HTTP 429 与 `Retry-After`；该状态保存在当前 Web 进程内，重启后清空。未配置可信代理时一律使用直连 IP，避免客户端伪造转发头绕过限制。

Token 与密码只出现在对应 POST 请求体中；浏览器所有者仍可在开发者工具的当次网络请求里查看自己输入的值，这是浏览器端无法隐藏的。服务端 Cookie 只保存签名认证状态，不保存 Token、用户名或密码。

### 示例

```yaml
KEMO_API_KEY: "replace-with-local-secret"
KEMO_BASE_URL: "http://127.0.0.1:8741"
KEMO_MODEL: "my-model"

WEB_HOST: "127.0.0.1"
WEB_PORT: "1357"
WEB_USERNAME: ""
WEB_PASSWORD: ""
WEB_ACCOUNTS_FILE: ""
WEB_SESSION_SECRET: ""
WEB_SESSION_COOKIE_NAME: "kemo_agent_session"
WEB_SESSION_COOKIE_SECURE: "false"
WEB_AUTH_IP_MAX_FAILURES: ""
WEB_AUTH_IP_WINDOW_SECONDS: "600"
WEB_AUTH_IP_LOCK_SECONDS: "900"
WEB_ALLOWED_HOSTS: ""
WEB_ALLOWED_ORIGINS: ""
WEB_MAX_JSON_BODY_BYTES: "2097152"
WEB_AUTH_IP_MAX_KEYS: "10000"
WEB_AUTH_TRUSTED_PROXIES: ""

HTTP_PROXY: ""
HTTPS_PROXY: ""
TAVILY_API_KEY: ""
```

### 安全规则

1. `kemo.yaml` 不提交版本库；只提交不含真实值的 `kemo.yaml.example`。
2. 不把 `kemo.yaml` 内容复制到知识库、记忆、截图、日志或错误报告。
3. 怀疑泄露时立即轮换密钥，不能只删除文件记录。
4. 对外监听 Web 时必须同时考虑认证、防火墙、反向代理和 HTTPS；HTTPS 部署必须设置 `WEB_SESSION_COOKIE_SECURE=true`。
5. 自动化部署优先使用操作系统或平台的 Secret 管理，而不是把生产密钥写入镜像。

---

## global_config.yaml 配置项手册

> 文档版本：CardStream v1
> 最后核对：2026-11-03
> 事实来源：`config/global_config.yaml`、`run/config/`、`run/engine.py`、`run/conversation/`、`run/context/`、`run/scheduler/`

kemo-agent 全局配置文件，位于 `config/global_config.yaml`。所有用户共享这些默认值，用户级 `user_config.yaml` 可覆盖其中非 `USER_ONLY_SECTIONS` 的字段。

修改配置前先查本手册；部署级密钥和 Web 启动参数见 本文“环境变量”章节，用户覆盖规则见 本文“用户配置”章节。未知字段是否生效以当前加载器和使用方代码为准，不应仅因 JSON 能保存就视为受支持。

---

### schema_version

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `schema_version` | int | `1` | 配置文件结构版本号，用于格式升级时的兼容判断 |

---

### provider_runtime — Provider 运行时并发控制

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `max_concurrent_requests` | int | `10` | 进程级总闸，Web、外部消息、Cron、维护任务和子代理共享；每一次真实 LLM API 请求独立占槽，工具执行期间释放槽位 |
| `request_semaphore_timeout` | float | `300.0` | 获取并发槽位的超时秒数；超时后抛出 `ProviderCongestionError` |
| `max_retries` | int | `5` | 主模型一次推理恢复序列及 CardStream 摘要请求的额外重试次数，不含首次；有效范围 0–5。Kemo 同一请求的传输续传另有独立限额，详见 Provider 专题 |

> 用户 `user_config.yaml` 中独立配置的 `provider_runtime` 会覆盖此全局值。

---

### tools — 工具调用

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `enabled` | bool | `true` | 全局工具开关。`false` 时所有 Provider 工具 schema 均不注册，智能体只能纯文本对话 |
| `timeout` | int | `240` | 单次工具调用未提供 `timeout` 参数时的默认秒数；工具 Schema 声明且调用方显式提供有效 `timeout` 时，以显式值为准，插件内部期限与框架看门狗使用同一有效值 |
| `consecutive_identical_call_limit` | int | `3` | 同一签名连续真实执行的上限；副作用重复拦截及闸门拒绝不计数，其他签名真实执行后重置。达到后阻止下一次执行 |
| `invalid_tool_arguments_retries` | int | `4` | 主智能体与子智能体对连续无效工具批次的纠错次数，范围 0–8，`0` 禁用。纠错使用新 `request_id` 并附具体提示；失败批次不执行，已经发布媒体时不重试 |

> 用户配置 `tools` 为对象深合并，可覆盖其中任意字段。

所有工具的模型可见结果统一受 100,000 JSON 字符上限约束，组件为 `run/tools/result_limits.py`，不是用户配置字段。主整合完整结果追加到 CardStream RAW，包含调用快照、执行 ID、状态和结果；超限时 VIEW 显式省略正文，提供部分预览和完整结果文件路径，旧对话在下次请求前更新视图并按实际 VIEW 重新计量。子代理在执行入口及最终请求边界使用相同限额，覆盖包装和续跑历史。文件导出失败时主整合保留 RAW 并明确报告，缺 RAW 归档的调用返回 `ToolResultTooLargeError`。工具已执行不等于业务成功，不能因结果省略或导出失败盲目重跑副作用；累计上下文仍受普通压缩与请求容量屏障管理。

---

### media_assets — 文件与媒体资源接续

在 `config/global_config.yaml` 中配置。引用期限默认 120 秒，额外素材目录默认不开放：

```yaml
media_assets:
  ttl_seconds: 120
  local_path_roots:
    alice:
      - tmp/media-work
```

Web 和本机 CLI 主会话的 `attach_media.paths` 与 `multimodal.paths` 可以直接使用当前任务所需的本机文件，
不需要配置 `local_path_roots`，也不要求文件在安装目录内。这个选填项只供 App（含桥接）、外部消息、
后台执行的计划步骤和子智能体免逐轮授权使用指定目录，仍只接受全局配置。
路径可用本地绝对路径或相对安装根目录的路径。只登记允许交给所选模型的素材目录。
跨用户文件、远程 URL、符号链接和目录联接仍被拒绝；不开放 Web 下载或外部消息的文件发送目录。

`ttl_seconds` 必须是正整数，单位为秒。Web 与 Android App 提交到对话的上传附件、
外部消息附件、运行中追加附件、`attach_media` / `multimodal` 装载的本地路径，以及
专用多模态与主模型保存的输出、`expand_call` 成功发布的拓展产物，统一登记到当前用户的 `runtime/media_assets.sqlite3`。
登记从附件进入当前对话或本地路径装载时开始计时，生成产物从保存并校验成功时开始计时；
附件与产物的 `reference_expires_at` 给出到期时间。只上传但未提交对话的文件不占用引用期限。
现有的每小时会话清扫也会删除数据库中已到期的引用行，不删除附件和产物文件。

同一安装、用户、来源和对话空间的后续 Run、隔离工具进程及获准子代理均可通过
`attach_media` 和 `multimodal` 接续；来源 `app`、`web`、`message:<platform>` 彼此隔离。
上传到网关后生成的远端 ID 也关联到本地文件，并沿用原引用的到期时间；读取、重传及添加
远端别名均不续期。网关 ID 失效时，可按当前通道从本地编码或重新上传。

外部消息原件由 Transport 在本轮结束后清理；框架先将已授权附件复制到当前用户
`file_upload/message/<module>/<unique-id>/`，复用时仍核对消息模块的绑定用户。
引用过期只清理索引，不删除用户上传、下载或导入的消息附件副本；文件沿用用户文件管理生命周期。
每次复用仍验证文件存在性、来源授权、校验和与模型能力。到期后可重新提交获准的 `paths`。
只有网关 ID、没有已保存本地文件的资产仍使用网关自己的有效期，不能由本配置延长。
期限变更对之后登记的资源生效；除 `local_path_roots` 外，用户配置沿用普通框架段的覆盖规则。

### history — 对话历史

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `consecutive_tool_fail_limit` | int | `5` | 同名工具连续失败的容忍上限。达到后本轮从 Provider 工具 schema 中临时移除该工具；其他工具穿插执行会重置连续失败计数 |

---

### history_summary — 历史摘要后台调度

历史摘要用于会话列表的标题和简介，使用独立持久调度线程，不占用 Web 请求线程，也不进入有容量上限的子代理内存队列。会话关闭并排队后，即使用户关闭网页，任务仍会由运行中的 RuntimeHost 继续处理。它读取 CardStream RAW 并更新会话元数据，不是写入 VIEW 的滚动上下文摘要。

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `poll_interval` | number | `5` | 持久摘要任务扫描间隔（秒），最小为 1 |
| `max_jobs_per_cycle` | int | `1` | 每个扫描周期最多领取的摘要任务数；多用户之间轮转领取，避免单用户长期独占 |
| `max_attempts` | int | `5` | 单个摘要任务的自动尝试上限；达到上限后进入 `exhausted`，等待用户手动重试 |
| `retry_delays_seconds` | int[] | `[30, 120, 600, 1800]` | 各次失败后的退避时间；超出数组长度时沿用最后一个值。Provider 拥塞和服务停止只推迟任务，不消耗失败次数 |

长对话按保守 Token 预算分块生成简介；即使单张 RAW 卡片正文超过预算，也会无损拆成多个片段。每块完成后写入持久断点，进程重启或中途失败后从最近断点继续，不重复处理已经成功的分块。

摘要结果优先通过受 Schema 约束的内部提交工具返回，不依赖模型自行拼写 JSON。若 Provider 不支持或模型没有遵循工具调用，系统会依次兼容文本 JSON、带“标题/摘要”标签的普通文本，并在连续格式失败时生成不含敏感凭据的本地保底卡片；Provider 网络、鉴权或服务错误仍进入持久重试，不会被格式保底掩盖。修改本段配置后需要重启运行时宿主才能应用到调度线程。

---

### prompt — System Prompt 注入控制

#### char_limits — 各 Prompt 段字符上限

所有上限均为注入时的截断保护，超过上限的内容会被截断。

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `user_soul` | `12000` | 用户人格段注入上限 |
| `agents_manual` | `26000` | 运行手册段注入上限 |
| `task_plan` | `6000` | 任务计划段注入上限 |
| `perception` | `20000` | 感知模块数据注入上限 |
| `expand_data` | `20000` | 拓展模块数据注入上限 |
| `skill_prompts` | `80000` | 技能提示词（共享技能 + 用户技能）注入上限 |
| `plugin_prompts` | `80000` | 插件提示词注入上限 |

> `global_soul`、子代理注册和四层记忆仍由各自独立逻辑控制；`user_soul` 与 `agents_manual` 使用上述 `char_limits`。知识文件不拼接到 System Prompt。启用的 Prompt 段注入模式固定为 `full`，不提供 `injection_mode` 配置项；整体记忆注入由全局 `memory.prompt_injection` 控制。

固定段顺序由 `run/config/prompt.py::PROMPT_SECTION_ORDER` 定义：用户人格、全局人格、手册、内置/用户子代理注册、插件、技能、拓展能力说明、永久记忆、热画像及三层临时记忆。有效历史置于固定段之后；任务计划、最新感知和实时拓展数据按此顺序在每个主 Provider 请求前重新读取并组成动态尾部，不进入固定段或历史卡片。相应字符预算仍有效。旧 `realtime_injection` 不再控制刷新时机；记忆修订时只替换记忆段，不借动态状态刷新重排固定历史前缀。

---

### memory — 记忆系统

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `storage_schema_version` | int | `3` | 旧设置接口兼容值，不控制迁移。版本页按需只读 `memory_meta.schema_version`，单独显示实际值与代码迁移目标。 |
| `prompt_injection` | bool | `true` | 仅全局配置的自动注入总开关；用户分类开关不能绕过它。关闭后只提示可通过工具检索，记忆存储、提取和工具授权保持原有规则 |
| `profile` | string | `companion` | 个人智能默认模式，开放 fact/relation/state；用户明确选择 work 时仅保留 fact。按用户覆盖，非法值加载失败 |
| `domain_rules` | object | 见下文 | companion 的关系晋升和状态续期规则；仅允许 relation/state，键或类型错误加载失败 |
| `extraction_mode` | string | `compression_only` | 记忆提取模式：`disabled` 关闭自动提取；`compression_only` 在会话关闭或 CardStream 压缩成功后登记 RAW seq 范围；`background` 允许 Maintenance 领取 pending RAW；旧 `on_commit` 或未指定模式时的 `auto_extract_on_commit: true` 读取时告警并映射为 `background`，不在请求线程同步提取；Web 不接受写入旧值 |
| `extraction_input_tokens` | int | `12000` | 后台/手动共用的正文提取预算，512..64000；按同一整合组织用户、引导、最终正文，工具卡片不计入正文；超大正文再分页 |
| `extraction_max_candidates_per_batch` | int | `60` | 每批实际处理的主题记忆候选，硬上限 80；其余持久待办续处理，满页继续提取未返回主题；不按每句话创建候选 |
| `important_memory_max_chars` | int | `24000` | 临时重要热画像的 Prompt 注入字符预算。分段画像按完整段选入，0 表示不注入 |
| `fragment_maintenance` | str | `auto` | 定时碎片整理。`preview` 仅统计本批重复候选，不改写碎片；`exact` 仅本地合并同层同域完全重复的碎片；`auto` 另按需调用模型整理同主题碎片、拆分、精简、归档冗余、维护标签与关联。非遗忘，不改变永久授权和晋升规则 |
| `important_memory_output_max_chars` | int | `24000` | 临时重要热画像模型输出的防失控硬上限；与注入预算语义独立，超过后拒绝本次更新且不覆盖旧热画像 |
| `history_read_enabled` | bool | `true` | 是否允许智能体使用 `history_search` 工具读取历史对话 |

全局配置示例：

```yaml
memory:
  prompt_injection: false
```

总开关与对应的用户分类开关同时开启才注入；都关时只提示仍可按授权检索。画像正文与动态失效集合绑定，过期、纠正标出对应段号；暂停、撤权和不明缺失禁止使用旧版。用户 memory.portrait_sources 独立于分层全文注入，缺省为临时三层和永久层；显式列表不自动扩充，[] 明确不取材。关闭某层原文注入不会撤销其取材授权。

#### temporary_injection_limits — 临时记忆注入上限

按**文件数量**截断。work 层内按权重降序与文件名排序，companion 临时层内先 state、再 relation、再 fact，
各域内仍按权重降序与文件名排序；永久层排序保持原状。数量和字符预算不因 profile 改变。
仅限制单次 Prompt 注入，不限制磁盘存储数量。Kemo Graph 外挂不读取或改写这些上限，也不会减少本地记忆注入。

画像段绑定来源行和正文摘要，不影响原片的权重和普通注入配额；画像本身不作为前线证据。

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `half_year` | `100` | 半年层最多注入 100 个记忆文件 |
| `one_month` | `200` | 月层最多注入 200 个记忆文件 |
| `seven_days` | `300` | 周层最多注入 300 个记忆文件 |

#### tiers — 记忆层级与晋升规则

fact 始终使用下表；companion 的非 fact 规则：

| `memory.domain_rules` 字段 | 默认值 | 语义 |
|---|---|---|
| `relation.upgrade_threshold` | `1` | 独立本人证据可晋升，最多自动升至半年，之后滚动续期；0/null 不自动晋升 |
| `state.upgrade_threshold` | `null` | 已停用。state 固定 seven_days，不晋升；旧非空值会告警并忽略，Web 不允许修改 |
| `state.refresh_expiry_on_update` | `true` | companion 中 state 有新本人原话且状态实际变化时，刷新进入时间及到期时间，保留创建时间；false 保持原期限 |

阈值校验只接受 null 或非负整数（bool 不算整数），续期字段只接受 bool。
work 不应用域规则，但仍检查配置拼写和类型。fact 或未知域名不能写进 domain_rules。
A/B 与 state 正文统一目标 3200 字，硬限 4000 码点。state 同主题 revise，explicit 不是永久授权。
profile/domains 由宿主传给 self_improve，不放入参与幂等摘要的 source。

| 层级 | `days` | `upgrade_threshold` | `next` | 说明 |
|------|-------|---------------------|--------|------|
| `seven_days` | 7 | 3 | `one_month` | 基准 7 天，权重 ≥ 3 晋升到月层 |
| `one_month` | 30 | 10 | `half_year` | 基准 30 天，权重 ≥ 10 晋升到半年层 |
| `half_year` | 180 | 60 | null | 基准 180 天，权重 ≥ 60 晋升到永久记忆 |

权重规则：
- 只认宿主核实的本人证据。创建 W0，当日另一份独立确认可 +1；每片每上海自然日最多 +1。查看、编辑、工具、画像、摘要和助手复述不加权。
- 正阈值 P 下未达标：最后有效日 E=max(E,证据日+P)。达标立即晋升，W 归零并保留当日日锁。过期先退出正常检索，后台核对在途证据和补偿归档。
- 永久记忆有索引和来源，不累计权重、没有到期时间。详见 run/memory/lifecycle.md。

---

### agent_runtime — 智能体运行时

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `queue_maxsize` | int | `50` | 用户级总等待上限；0 为无界。有界时自动启用空间入队保护，见下方说明 |
| `default_timeout` | int | `1800` | 有界子代理和未另设时限的用户定时任务的默认秒数；不为托管本地模型循环添加总时限 |
| `completion_drain_timeout_seconds` | number | `1200` | 主任务取消／异常收尾等待上界，独立于 default_timeout；到点不代表执行退出 |
| `timeout_survival_seconds` | number | `120` | 到期后的有限收尾期；可恢复业务任务保存部分结论并标记 `timed_out`，非恢复执行器自然完成才标记 `completed_after_timeout`；0 表示禁用收尾宽限 |

业务子代理的任务级预算不是新的用户配置项：主智能体在 `subagent_dispatch`
call/resume 中显式设置 `max_tool_calls`（正整数，0 为不限工具次数）与 `timeout`
（正数秒）。省略时使用默认，resume 沿用上一段有效预算；内部重试不重置计数。
可恢复的本地 LLM 业务任务到期后保留结论并 timed_out，不能把收尾部分成果当成
completed_after_timeout；后者仅适用于已有不支持恢复的执行器合同。
工具额度停止为 tool_limit，可显式续跑同任务，权限和 API 池保护不变。

> 每个用户的 `AgentScheduler` 使用独立有界队列；普通子任务有界并行，上限沿用共享
> Provider 请求池的实际 `max_requests`，不新增并发配置。`background_serial` 维护任务保留
> 用户级串行锁；主/子模型的真实 API 请求仍共同受进程级 Provider 总闸限制。
> 任务顺序、未退出执行器占额及 `wait` 合同见 `knowledge/global/runtime/agent-task-coordination.md`。

有界时单空间最多等待 `ceil(queue_maxsize/2)` 项，另为没有待执行项的新空间保护
`min(5,floor(queue_maxsize/5))` 个总队列位置；默认对应单空间 25、总等待上限 50、
新空间保护位 5。保护位不是额外容量，不增加配置项或独立 API 并发；仅影响等待任务入队，
空闲执行槽仍可借用。`0` 的无界配置不提供硬等待区保护。
公平轮转与容量边界见 `knowledge/global/runtime/agent-task-coordination.md` 的“对话空间公平与多窗口余量”。

---

### task_plan — 任务计划

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `max_steps` | int | `20` | 单个任务计划的最大步骤数 |

> 用户配置的 `task_plan.auto_accept` 控制是否自动执行计划；全局配置不包含此字段。

---

### cron — 定时调度

以下为实例级调度设置。用户任务重试策略只写入任务定义，不写入全局配置：

| 用户任务字段 | 默认值 | 约束 |
|---|---:|---|
| `retry_max_retries` | 0 | 0–10 的整数，首次执行之外的次数 |
| `retry_initial_seconds` | 60 | 1–3600 秒，首次重试等待 |
| `retry_max_seconds` | 900 | 1–86400 秒且不小于首次等待，指数退避封顶 |
| `retry_on_timeout` | false | 布尔值；开启后也必须确认旧执行已退出 |

Web、`task_time` 与 `time_plan` 采用同一策略；编辑时未提交的字段保留原值。状态、迁移与副作用边界见 `knowledge/global/runtime/task-automation.md`。

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `enabled` | bool | `true` | 是否启用 cron 调度器 |
| `token_retention_days` | int | `0` | 全局 Token 数值日志的保留天数；0 为长期，1–3650 为含今天的北京时间自然日。按期清理计量，不删除对话、记忆或普通日志 |
| `history_retention_days` | int | `7` | `agent` 模式定时任务生成的历史对话保留天数，范围 0–3650；`0` 表示永久保留。该字段只接受全局配置，用户配置不能覆盖 |
| `log_retention_days` | int | `30` | 实例级 Cron 与外部消息结构化日志保留天数；环境变量优先，0 不自动清理，缺失/非法值兜底 90 天。每次写入重新读取，策略变更不受同日已清理限制；每表每批最多删除 1000 条，余量在后续写入继续处理。与历史会话保留期独立 |
| `task_cron_system.expand_update.interval_seconds` | int | `30` | 独立采集进程的拓展刷新周期，正整数秒；优先于旧顶层别名，新键非法则拒绝配置 |
| `session_idle_close_seconds` | int | `5400` | 有数据会话无活动后进入记忆队列并归档的闲置阈值（默认 90 分钟）；范围为至少 3600 秒。该字段只接受全局配置，用户配置不能覆盖；空 Web 会话仍使用独立的 90 秒删除宽限 |
| `poll_interval` | int | `30` | 任务轮询间隔（秒）。运行时会自动取它与 `sense_update_rate`、`expand_update_rate` 的最小值，保证短周期任务按时被扫描 |
| `avoid_congestion` | bool | `true` | 是否启用 Provider 拥塞避免 |
| `congestion_threshold_ratio` | float | `0.2` | 拥塞阈值比例。当 Provider 可用槽位低于此比例时，推迟普通用户任务和重型系统任务；全局感知/拓展采集不退避 |

---

### task_cron_system — 系统定时任务

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `sense_update_rate` | int | `5` | 全局感知模块数据刷新间隔（秒）。缺失或非法值回退到 5 |
| `expand_update_rate` | int | `30` | 旧兼容别名；仅 `cron.task_cron_system.expand_update.interval_seconds` 缺失时使用。缺失或非法值回退30秒 |
| `module_update_timeout` | number | `120` | 每个感知/拓展采集脚本的独立子进程超时（秒）；非法值回退到 120，最大 3600 |
| `runtime_checkpoint_seconds` | number | `300` | 高频系统任务的 `latest_run_at/next_run_at` 内存状态写回任务 JSON 的检查点间隔（秒，1..3600）；后台调度器通过跨进程租约保证每个 root 只有一个系统任务领导者，前台单次扫描在释放租约前写回位置，异常与正常停机仍会立即落盘 |
| `success_log_flush_seconds` | number | `3600` | 系统任务统计的内存聚合窗口（秒，1..3600）；仅明确无变化的成功省略逐次日志，变化未知/为真、每次 partial/failed 均即时写入并计入统计。循环按截止时间冲刷，正常停机强制冲刷，异常退出可丢未冲刷统计 |

> 两个刷新间隔也影响 `cron.poll_interval` 的最小轮询粒度；单模块超时不改变轮询频率。
>
> 感知 Web API 使用与调度器相同的校验逻辑读取全局 `sense_update_rate`，返回 `update_interval_seconds` 和兼容显示文本。频率不写入单个 `module.yaml`；用户配置中的同名字段也不作为全局调度或页面展示来源。
>
> 感知默认5秒、拓展默认30秒，由独立采集进程的两条调度分别执行。同根拓展模块最多4个并行，主宿主只读快照；不迁移 WebSocket 服务。两个持久化间隔只减少无变化状态和成功日志的写盘次数，不延迟失败诊断。进程监护与真实退出语义见 `knowledge/global/runtime/task-automation.md`。

---

### runtime_host — 运行时宿主

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `enable_background_scheduler` | bool | `true` | 是否在启动时自动开启统一后台调度器。启用时宿主自动管理 Cron 调度、上下文整理、记忆到期晋升检查及感知/拓展数据刷新 |

---

### message — 外部消息路由

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `max_workers` | int | `8` | 消息处理线程池大小 |
| `max_queued_messages` | int | `20` | 消息等待队列上限。为 0 时保持无界兼容模式；队列满抛出 `MessageQueueFullError` |

> 外部消息总容量 = `max_workers + max_queued_messages`。

---

### web — Web 服务

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `max_concurrent_chats` | int | `3` | 单用户最大并发聊天数。空闲闸门会自动采用新保存的 Web 限制 |
| `max_pending_chats` | int | `5` | 单用户聊天等待队列上限。队列满或等待超时返回 HTTP 503 |
| `sensitive_input_check` | bool | `false` | 仅全局。开启后仅在 Web 用户提交消息、引导或自定义决策回复时检查疑似凭据，不检查智能体执行内容。保存后立即生效。 |
| `pending_chat_timeout` | float | `30.0` | 排队等待超时秒数 |
| `sse_heartbeat_seconds` | float | `15.0` | 已建立的 `/api/chat` SSE 流在业务事件静默时发送注释心跳；全局与用户配置均支持。有效值钳制到 1～30 秒，布尔值、非数字、非有限值回退 15 秒 |

响应头 `X-Kemo-Heartbeat-Seconds` 表示本次流实际采用的间隔，修改配置对下一次请求生效。
反代须关闭 SSE 缓冲，空闲读取超时应大于心跳间隔；请求进入 SSE 前仍可能排队并返回 HTTP 503，
此阶段不发送心跳，反代首次响应等待需大于 `pending_chat_timeout` 并留出准备余量。心跳不延长
工具/Provider 的执行期限，也不提供断流重放。消费者生命周期见 `knowledge/global/overview/architecture-overview.md`。

---

### agents — 智能体上下文与压缩

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `token_limit` | int | `1000000` | 框架配置窗口；模型未声明最大输入及上下文窗口时，对话用量浮层和有效输入预算的配置兜底 |
| `context_compression_mode` | str | 未设置 | 主对话的 `fixed_ratio`（固定比例）、`soft_limit`（手动软上限）或 `auto`（自动阈值）；省略时沿用旧值判断 |
| `max_active_context_tokens` | int | `384000` | 手动软上限；旧配置以 `0` 表示固定比例。Auto 不使用此值 |
| `token_compression_ratio` | float | `0.3` | 有效历史 Token 的软目标比例；必须实际缩减并装入请求容量，但不因略超比例丢弃有用检查点 |
| `output_reserve` | int | `10000` | 上下文计算的输出余量；与模型请求的生成上限分开，只有实际生成上限更小时才减少预留 |
| `compression_timeout_seconds` | number | `1800` | 一次完整 CardStream 压缩的总时长上限（秒），所有片段与重试共享，不逐请求重置 |
| `important_memory_review_hours` | int | `3` | 宿主级临时重要记忆巡检间隔（小时）。Cron 据此创建唯一系统 recurring 任务，到期后按用户分别执行；不支持用户级时间表 |
| `daily_memory_review_time` | str | 源码 07:30 至 23:30 每两小时；缺省回退 `"02:00"` | 宿主级每日记忆整理时点（北京时间 HH:MM，多项用逗号分隔，如 `"02:00, 14:30, 21:00"`）。Cron 去重、排序，在同一系统 daily 任务内按用户扫描；不支持用户级时间表 |

CardStream 将所有历史事件保存在 `users/<user>/history/cards.sqlite3`。RAW 在追加后不可变；VIEW 可写入续跑检查点。每次主 Provider 请求前统一计算固定 Prompt、有效历史、动态尾部和工具 Schema；自动压缩与手动压缩共用请求屏障。摘要失败或提交冲突时保留原 VIEW。旧轮数/window 配置已退出运行时，不应重新添加。

压缩使用的输入容量优先采用当前用户所选模型声明的 `max_input_tokens`。同时声明总窗口时，
还须满足 `min(max_input_tokens, context_window - 实际输出预留)`；仅声明最大输入时直接使用，
不重复扣除预留，也不受仅用于显示和兜底的配置窗口裁剪。仅声明模型总窗口时采用
`context_window - 实际输出预留`；两者均未知时使用有效配置 `token_limit - 实际输出预留`。
固定比例模式取有效输入容量的 80%，手动软上限模式取手填值与该比例计算值的较小者；后者的历史软目标仍以有效历史和触发阈值的较小者乘 `token_compression_ratio`。Auto 在对话空间没有适用记录时以 384000 Token 起步（容量不足时下调），压缩成功后的有效决策由同一空间后续运行继承，服务重启不重置；参考范围 128000–864000 Token，最终以模型有效输入容量与压后剩余空间为准，不再受手填值或 80% 限制。没有合适阈值时暂缓预防性压缩，由宿主在硬上限前复查。硬容量、显式压缩及 Provider 超限恢复保持有效。
网页「设置 → 记忆与上下文」显示当前 run 的实际模式，保存修改只更新新 run 的全局默认。在工作面板的「摘要卡片」可查看最新检查点。
对话输入坞用量浮层按模型声明总窗口、独立输入预算、配置窗口的顺序确定刻度，并标注来源。
有效输入上限与压缩阈值取运行时数据。顶部模型菜单仍单列全局配置窗口，模型能力不回写全局配置。
主模型与子智能体的生成上限优先使用显式 `max_tokens`，否则使用当前模型声明的
`max_output_tokens`；两者均存在时受模型上限约束，均未知时省略生成上限，由上游决定。
`output_reserve` 是最低预留，不把模型生成固定限制在该值。模型声明总窗口且生成上限已知时，
每次主请求和子智能体请求（含参数纠错请求）都按完整输入估算重新限制：
`min(配置/模型生成上限, context_window - 本轮完整输入)`。主请求采用请求屏障中
卡片占用与经 usage 校准的完整请求估算的较大值，包含提示词、历史、工具定义、动态状态及媒体。
例如总窗口1000000、最大输入1000000、最低预留10000、模型输出上限384000时，
有效输入为990000，固定比例模式的软阈值为792000；完整输入占用700000时，本轮输出最多300000。
没有声明总窗口时不把全局显示窗口当成模型共享窗口；输出上限未知时仍由上游决定。
网页同时展示最低输出预留与当前可用输出上限（本地估算），能力容量未知时明确显示配置兜底。
大批次摘要建议约 16K Token（16,384），够用就可更短，必要时可保留更多关键事实；实际硬上限为 64,000 Token 与本批容纳容量的较小值，不固定预留 64,000 Token。
摘要生成额度与正文上限分开：较大批次首发最多 32,768 Token，输出截断时按剩余重试额度扩到最多 64,000 Token，同时遵守模型声明的输出和共享窗口限制。
历史目标为有效历史 Token × 压缩比例，并受固定段、动态尾部和 Schema 占用后剩余容量约束；这些固定内容不参与比例基数。
摘要 Token 包含其历史消息标签及 JSON 字符串转义；摘要消息封装和保留后缀投影另行核对，
避免摘要本体符合预算却在原生消息组装后超限。
摘要最小结构都装不下时不调用模型；原请求能装下且仅自动阈值触发时跳过无收益压缩，
手动请求或真实超容量仍报错。

过大的连续历史前缀按完整卡片分片，临时滚动摘要仅存在内存中；全部成功后，在一次事务中
检查候选摘要、保留后缀及完整请求容量，再提交 VIEW。中途失败保留旧 VIEW 及独立新到卡片。
片段共用 `provider_runtime.max_retries` 规定的额外失败重试额度和一次总 deadline。
usage 累计所有已收到的响应，包括无效候选和后续失败前的成功片段，不把失败当零消耗。
原生媒体的二进制载荷不按文字计量，每块暂用 1024 Token 本地预留并结合实际 usage 校准；
它不是厂商精确的图像、音频或视频 tokenizer，也不截断原媒体。普通 JSON/工具结果字符串按文字计量。
usage 校准按模型、计量版本及原生媒体类型集合隔离，不把媒体消耗造成的估算偏差套到后续纯文字请求。
只读状态页复用同协议、地址、凭据身份和模型的有效能力缓存（含目录提供的自定义能力 URL）
计算输入/输出预算，不主动发起能力查询；与运行时共用 5 分钟新鲜期和自上次成功读取起
最多 30 分钟的旧声明使用期，刷新失败时不延长此期限。
无有效声明时明确标为能力未知，不把配置容量冒充模型实际窗口。

---

### 与 user_config.yaml 的关系

`global_config.yaml` 提供全局默认值。用户可在 `user_config.yaml` 中覆盖部分字段。

| 维度 | global_config.yaml | user_config.yaml |
|------|-------------------|-----------------|
| 作用域 | 所有用户 | 单个用户 |
| 覆盖性 | 默认值 | 可覆盖全局值 |
| 用户独有字段 | 无 | `provider`、`agent_models`、`multimodal_models`、`multimodal_routing`、`knowledge`、`skills`、`expand`、`perception`、`plugins`、`agent_runtime`（部分） |
| 修改方式 | 直接编辑文件 | Web 配置面板或直接编辑文件 |

#### 白名单规则

用户配置中的白名单字段（`skills.shared_whitelist`、`expand.global_whitelist`、`expand.shared_whitelist`、`perception.global_whitelist`、`plugins.whitelist`）遵循：
- 空数组 `[]` = 全部启用
- 有值 = 只启用列出的项

> 注意：全局配置中不含白名单字段。白名单仅存在于用户配置中。

#### 覆盖行为

- 用户配置中的 `provider`、`knowledge`、`skills`、`expand`、`perception`、`plugins` 等段是用户专属，不从全局配置兜底
- 其他框架段按对象深合并：用户配置中的字段覆盖全局默认值，未提供的字段继承全局值
- 修改全局配置后无需重启，下次请求自动生效

---

## user_config.yaml 配置项手册

> 文档版本：v2.4
> 最后核对：2026-08-07
> 事实来源：`template/user/user_config.yaml`、`run/config/`、`provider/protocol/models.py`

kemo-agent 用户级配置文件，位于 `users/<用户名>/user_config.yaml`。用户可在此覆盖全局默认值，也可通过 Web UI 配置面板修改。

目录和数据文件职责见 `knowledge/global/engineering/knowledge-and-user-data.md`；环境变量兜底和密钥优先级见本文“环境变量”章节。配置保存后，当前 Run 不会中途改变 Provider 或权限，下一次 Run 才使用新的合并结果；需要重建 RuntimeHost 组件的参数应重启服务。

配置分两类：
- **用户独有段**：`provider`、`agent_models`、`multimodal_models`、`multimodal_routing`、`knowledge`、`skills`、`expand`、`perception`、`plugins` — 只从用户配置读取，全局配置不兜底
- **框架覆盖段**：其余段按对象深合并，用户配置中的字段覆盖全局默认值，未提供的字段继承全局值

---

### schema_version

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `schema_version` | int | `1` | 配置文件结构版本号，用于格式升级时的兼容判断 |

---

### provider — LLM API 配置

**这是用户首次使用时最需要填写的配置组。** `user_create.py` 的交互式引导也只配置这组。

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `type` | string | — | Provider 类型。`"kemo"` = Kemo 网关原生模式，`"chat"` = 标准 Chat Completions 模式。启动前选择，运行中不自动回退 |
| `base_url` | string | — | API 基础地址。Kemo 默认 `http://127.0.0.1:8741`；Chat 默认 `https://api.openai.com/v1`，仅裸根地址补 `/v1`，自定义路径保留 |
| `api_key` | string | — | API 密钥。优先级高于 `api_key_env` |
| `api_key_env` | string | — | 仅允许 KEMO_API_KEY / OPENAI_API_KEY / DEEPSEEK_API_KEY / ANTHROPIC_API_KEY；未命中抛 ConfigError，内联密钥不豁免。留空按类型默认；密钥读取仍以 api_key 优先 |
| `model` | string | — | 默认对话模型名，如 `"deepseek-chat"` |
| `stream` | bool | `true` | 是否启用流式输出 |
| `timeout` | number | `120` | 普通 Provider 请求超时秒数。专用多模态调用未显式配置时会改用当前工具期限并预留 5 秒收尾；显式配置后仍受工具期限上限约束 |
| `reasoning_effort` | string | `"medium"` | 保存的逻辑思考档位。Chat 由框架按实际模型自动选择能力及传输档案，已支持时发送对应思考字段，未知或缺少映射时不虚报启用；无需用户手写能力配置或自行检测。Kemo 以网关有序档位为准并过滤 `none`。保存值失效时优先 `medium`，否则使用声明首项；不支持或无可用声明时不提交 reasoning |
| `input_modalities` | string[] | `["text"]` | 主模型已确认支持的输入模态；必须包含 `text`。Chat 只允许增加 `image`；Kemo 还可声明 `audio`、`video`、`file`，并会与网关能力声明交叉验证 |

#### 密钥优先级

`api_key`（明文） > `api_key_env`（环境变量名） > 全局 `kemo.yaml` 兜底

#### 地址优先级

1. `user_config.yaml → provider.base_url`
2. `KEMO_BASE_URL` / `OPENAI_BASE_URL` 环境变量
3. Provider 类型对应的内置默认地址（chat → OpenAI 默认，kemo → `http://127.0.0.1:8741`）

最终地址统一去除尾部 `/`。Chat 未配置地址时使用内置默认值，只填写裸根地址时沿用 `/v1` 默认；显式 API 前缀和查询参数保留，`/chat/completions` 只追加一次。

#### Chat 传输层行为（不可配置，代码内置）

Chat 兼容传输的重试与降级行为是内置的保守策略，不提供配置项：

- 自动能力：用户覆盖、内置精确型号档案、基础兼容策略三层；基础工具调用不要求手写 capabilities，未知高级能力不默认全开。兼容假设与已维护档案有来源标记；
- 网络重试：HTTP 传输层单次发送，错误和 `Retry-After`（上限 10 秒）交统一运行级重试所有者；
- 工具不支持：明确报错，不剥离工具字段后静默降级；
- 请求净化：永不向上游注入 `reasoning_effort`、`reasoning_enabled`、`stream_options`。

行为细节见 `knowledge/global/runtime/provider-reliability.md` 的 "Chat Completions 兼容链路" 章节。

#### Kemo 动态思考档位

- 仅当已保存协议为 `kemo`、Base URL 与网关调用密钥有效且模型目录可读取时，Web 才从模型条目的 `capabilities_url` 获取当前模型档位；普通 `chat` 协议保持原固定五档链路。
- 网关返回的有序 `reasoning.efforts` 是界面和运行时的唯一可选项。顶部模型弹层与 Provider 配置页按返回顺序动态生成同一组卡片；返回三档就展示三档，返回七档就展示七档。框架不维护 Kemo 档位白名单，表示关闭思考的 `none` 即使被返回也必须过滤。客户端保存并原样提交其余 Kemo 逻辑档位，不按模型名猜测，也不执行 `reasoning_effort_map` 到厂商档位的转换。
- `reasoning.supported=false`、档位列表为空，或首次能力查询失败时，界面不显示固定五档，运行时省略 `reasoning`。刷新失败但存在短期成功缓存时可继续使用缓存，并明确标记为旧能力信息。
- 模型、Base URL 或 API Key 改变后会按新的能力缓存身份重新读取；Web 能力接口只接收模型名，API Key 不会发送给浏览器或出现在响应中。

#### Provider 工具调用终态

- `chat` 模式同时兼容现代 `tool_calls` 与旧式单个 `function_call`。工具参数必须是完整 JSON 对象；空参数可规范化为空对象，但无效 JSON 或数组、字符串等非对象根节点不会进入工具执行。
- `finish_reason=length`、`max_tokens`、`max_output_tokens` 或 `content_filter` 会映射为统一 `incomplete`。即使响应中已经出现工具名称或部分参数，也只保留诊断信息，不执行该批工具。
- `kemo` 模式以网关统一终态为准；若 `ToolCallItem.parse_error` 非空，框架在统一运行事件层拒绝执行。该保护不改变 Kemo 协议字段，也不触发跨协议回退。
- Chat 流优先使用标准 `[DONE]`。部分兼容服务在已经提供明确 `finish_reason` 后以正常 EOF 关闭时可以收束；没有 `[DONE]`、没有 `finish_reason` 或在 JSON 帧中途断开仍视为传输失败。

---

### agent_models — 子代理专用模型

子代理三档模型配置。任一字段留空时继承 `provider.model`。

| 字段 | 说明 |
|------|------|
| `default` | 普通子代理用模型 |
| `cheap` | 轻量子代理用模型；历史对话摘要也使用此档位 |
| `reasoning` | 推理型子代理用模型 |

---

### multimodal_models — 多模态模型覆盖

默认全部为空字符串。专用多模态工具只调用明确填写的能力模型，避免把不支持该操作的主模型当作兜底；主模型直传由 `provider.input_modalities` 和 Kemo 网关能力共同决定。

| 字段 | 说明 |
|------|------|
| `vision` | 识图/多模态理解 |
| `image_generation` | 文生图 |
| `image_edit` | 图生图/图像编辑 |
| `audio_transcription` | 语音转文字 |
| `speech_generation` | 文生语音 |
| `speech_to_speech` | 语音生语音 |
| `video_understanding` | 视频理解、时间轴摘要 |
| `video_generation` | 视频生成 |
| `file_understanding` | 文件理解、文档摘要、信息提取与问答；具体格式以模型及网关适配器支持为准 |

> 不含 embedding 和 rerank。Chat 模式只保证文本、工具和图片识别。音频、视频、普通文件输入及所有媒体生成/转换只在 Kemo 模式启用；Kemo 同时校验输入/输出模态及对应操作，不会跨协议自动回退。文件理解沿用标准 `conversation` 操作，不新增协议操作名，也不要求 `extensions.operations.file_understanding`。

`file_understanding` 由 `multimodal(action="analyze_file")` 使用，须显式指定模型，并校验其 `file`
输入和 `text` 输出能力；`conversation` 被明确禁用时拒绝调用。主模型已接收文件时仍直接处理；
未接收且已配置本项时，首次输入及运行中引导的附件说明会提示调用专用工具。未配置本项时
继续使用 `file` 工具读取，不把普通主模型当作专用模型兜底。本项保存在用户配置，不写入全局配置。

### multimodal_routing — 多模态路由

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `vision` | `"auto"` | `auto` = 主模型支持图片时优先直传，否则使用专用视觉模型；`main` = 仅主模型；`dedicated` = 仅 `multimodal_models.vision` |

路由对 Web 上传与外部消息资产一致生效。外部消息模块不能自行将图片作为 inline Content Block 发送给主模型。`multimodal` 工具还接受 `paths`：绝对路径或相对项目根目录的明确本地媒体会先登记、验证，再直接交给专用能力模型；这不会改变主模型的 `input_modalities` 声明。

图片文件在后端经过来源目录约束或显式本地路径登记、完整解码、真实格式与大小检查后，Chat 请求才会临时内联；Chat 图片仅接受 JPEG、PNG、WEBP 和 GIF，Base64 不写入 Web 状态或文本历史。Kemo 输入先通过认证 Asset API 流式上传，再以远端 `asset_id` 进入请求；生成结果经下载和 SHA-256 校验后防重名保存到用户 `download` 目录。专用插件不重复携带主对话历史。

识别类动作（图片理解、音频转写、视频理解、文件理解）只对明确标记为可重试的瞬时错误进行一次额外尝试。生成、编辑和转换类动作不自动重试，避免重复计费或产生重复产物。失败结果不会作为下一次调用的结果；智能体根据错误分类再次调用时会真正发起新请求，同名工具连续失败保护仍然生效。

---

### provider_runtime — Provider 运行时并发控制

覆盖全局 `global_config.yaml → provider_runtime`。按对象深合并。

| 字段 | 类型 | 全局默认值 | 说明 |
|------|------|-----------|------|
| `max_concurrent_requests` | int | 10 | 进程级总闸，所有 LLM API 请求共享；工具执行期间释放槽位 |
| `request_semaphore_timeout` | float | 300.0 | 获取并发槽位的超时秒数 |
| `max_retries` | int | 5 | 主模型一次推理恢复序列及 CardStream 摘要请求的额外重试次数，0–5；首次不计入 |

---

### task_plan — 任务计划

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `auto_accept` | bool | `false` | 是否自动批准任务计划。`true` 时跳过等待，`false` 时默认需手动批准 |
| `auto_accept_on_timeout` | bool | `false` | 当前用户的 Web 聊天新计划待批准满 30 分钟时，允许后台调度器领取。只对开启后新建的计划生效，不影响已存在的截止时间；拒绝或修改计划后不会自动执行 |
| `auto_retry_on_fix` | bool | `false` | 修正 paused/failed 计划或重试 failed/cancelled 步骤后，是否自动恢复为 `approved` 并等待执行器原子领取；计划自身 `auto_accept=true` 时同样会自动恢复 |

---

### tools — 工具调用

覆盖全局 `global_config.yaml → tools`。按对象深合并。

| 字段 | 类型 | 全局默认值 | 说明 |
|------|------|-----------|------|
| `timeout` | int | 240 | 工具未显式提供 `timeout` 时的默认秒数；显式有效参数会覆盖此值，并同时作用于插件内部期限和框架看门狗 |
| `consecutive_identical_call_limit` | int | 3 | 相同参数连续真实执行同一工具的上限，副作用重复拦截/闸门拒绝不计数 |
| `invalid_tool_arguments_retries` | int | 4 | 连续无效工具批次的模型纠错次数，范围 0–8，`0` 禁用；纠错使用新请求 ID，失败批次不执行，已经发布媒体时不重试 |

> 注意：`tools.enabled` 不在用户配置中覆盖，仅全局配置控制。

主整合与子代理共用 100,000 JSON 字符的结果上限，不是用户配置字段。CardStream 完整保存 RAW，以受限 VIEW 参与请求与上下文计量；超限优先保存完整文件并回传部分预览、省略说明和路径。文件导出失败时主整合仍保留 RAW，子代理等无 RAW 归档的执行返回受控错误。旧对话在下一请求前收窄活跃超长结果，完整原文不变。文件读取可使用 `stat` 和 `read_range` 主动分段；长单行 JSON 应解析后提取少量字段，不能反复把完整结果读回。结果省略或导出失败不能作为重跑已执行副作用的依据。

---

### history — 对话历史

覆盖全局 `global_config.yaml → history`。按对象深合并。

| 字段 | 类型 | 全局默认值 | 说明 |
|------|------|-----------|------|
| `consecutive_tool_fail_limit` | int | 5 | 同名工具连续失败后临时移除的容忍上限 |

---

### prompt — System Prompt 注入控制

覆盖全局 `global_config.yaml → prompt`。按对象深合并。

| 字段 | 类型 | 说明 |
|------|------|------|
| `char_limits` | object | 各 Prompt 段字符上限。同全局结构：`user_soul`、`agents_manual`、`task_plan`、`perception`、`expand_data`、`skill_prompts`、`plugin_prompts`；超限在段诊断中标记 `truncated=true`。 |

启用的 Prompt 段注入模式固定为 `full`，不提供 `injection_mode` 配置项；整体记忆注入由全局 `memory.prompt_injection` 控制。旧配置中全部为 `full` 的声明可兼容读取，但不会再影响运行时。

---

### knowledge — 知识库开关

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `use_shared` | bool | `true` | 是否允许子智能体访问共享知识路径 |
| `use_global` | bool | `true` | 是否允许子智能体访问全局知识路径 |

> 用户级知识路径始终在可用范围内，无需开关。此配置控制访问范围，不将知识文件加入 System Prompt。

---

### skills — 技能白名单

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `shared_whitelist` | array | `[]` | 共享技能白名单。空数组 = 全部启用。填入技能目录名（支持相对路径如 `development/python`）则只启用列出的 |

> 用户技能（`users/<name>/user_skills/`）始终允许，不受白名单控制。技能只注入 Prompt 提示词，不注册可执行工具。`user_whitelist` 已从配置契约删除。

---

### expand — 拓展模块白名单

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `shared_whitelist` | array | `[]` | 共享拓展白名单。空 = 全部启用 |
| `global_whitelist` | array | `[]` | 全局拓展白名单。空 = 全部启用 |
| `prompt_injection` | bool | `true` | 实时数据注入闸门。`false` 时动态尾部省略拓展数据，不影响后台更新、能力说明或主动调用 |

> 用户拓展（`users/<name>/expand/`）始终按当前用户目录动态解析，不受白名单控制。实时数据每次主请求前读取最新已发布快照；旧 `realtime_injection` 不再决定刷新时机。

---

### perception — 感知模块白名单

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `global_whitelist` | array | `[]` | 全局感知模块白名单。空 = 全部启用 |
| `prompt_injection` | bool | `true` | 动态尾部的感知注入闸门；关闭后后台采集仍可继续 |

> 感知模块位于 `sense/`，只采集系统数据，不提供操控接口。每次主请求前读取最新已发布快照，携带来源及时间信息进入动态尾部；旧 `realtime_injection` 不再决定刷新时机。

---

### plugins — 插件白名单

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `whitelist` | array | `[]` | 内置插件白名单。空 = 全部启用。填入插件名则只启用列出的 |

---

### memory — 记忆系统

覆盖全局 `global_config.yaml → memory`，按对象深合并；`prompt_injection` 仅由全局控制，用户配置不能覆盖，用户配置 API 拒绝写入该字段。三个分类注入开关仅属于用户配置，默认开启，忽略全局文件中的同名值，全局配置 API 拒绝写入。Web 设置页将分类开关与周、月、半年注入数量上限保存到当前用户，不影响其他用户；未设置的数量上限仍沿用现有全局默认值。

例如仅自动注入有效的临时重要记忆，在 `users/<name>/user_config.yaml` 中设置：

```yaml
memory:
  temporary_prompt_injection: false
  permanent_prompt_injection: false
  important_prompt_injection: true
```

仍需全局 `memory.prompt_injection: true`。三个用户开关都关闭时不自动注入任何记忆；全局总开关关闭时，即使三个用户开关均开启，也不自动注入。带时效提醒的画像仍受这两级开关和字符预算约束。

| 字段 | 类型 | 全局默认值 | 说明 |
|------|------|-----------|------|
| `temporary_prompt_injection` | bool | `true`（用户默认值） | 周、月、半年原文注入及其数量上限 |
| `permanent_prompt_injection` | bool | `true`（用户默认值） | 永久记忆原文注入 |
| `tiered_prompt_injection` | bool | 兼容旧配置 | 仅为缺省的临时或永久开关提供回退；显式新值优先。诊断中的 tiered 表示任一原文层启用 |
| `important_prompt_injection` | bool | `true`（用户默认值） | 独立控制临时重要热画像注入，还需全局总开关开启且有可用画像 |
| `portrait_sources` | string[] | 临时三层和永久层 | 受档案模式约束的画像来源与定时语义整理范围，不控制原文注入 |
| `profile` | string | `companion` | 默认个人模式开放 fact/relation/state；选择 work 时仅保留 fact |
| `domain_rules` | object | relation 阈值1；state 不晋升、正文更新续期 | 字段校验和生命周期边界见全局 memory 节 |
| `extraction_mode` | string | `compression_only` | `disabled` 关闭自动提取；`compression_only` 在会话关闭或 CardStream 压缩成功后登记 RAW seq；`background` 允许 Maintenance 领取 pending RAW |
| `extraction_input_tokens` | int | 12000 | 后台/手动共用正文 token 预算，512..64000；同一整合不按工具卡片数拆批，超大正文无损分页 |
| `extraction_max_candidates_per_batch` | int | 60 | 每批实际入库主题候选上限，硬上限 80；超限排队不丢弃，全部完成才推进源游标 |
| `temporary_injection_limits` | object | 100/200/300 | 三层临时记忆注入数量上限：`half_year`、`one_month`、`seven_days`。Kemo Graph 外挂不读取或改写这些上限，也不会减少本地记忆注入 |
| `important_memory_max_chars` | int | 24000 | 临时重要热画像的 Prompt 注入字符预算；注入时按完整段选择 |
| `important_memory_output_max_chars` | int | 24000 | 临时重要热画像输出防失控硬上限；与注入预算语义独立，超过后拒绝且不覆盖旧热画像 |
| `history_read_enabled` | bool | true | 是否允许智能体使用 `history_search` 工具 |

---

### agent_runtime — 智能体运行时

覆盖全局 `global_config.yaml → agent_runtime`。按对象深合并。

| 字段 | 类型 | 全局默认值 | 说明 |
|------|------|-----------|------|
| `queue_maxsize` | int | 50 | 用户级总等待上限；0 为无界。有界时自动启用空间入队保护，见“对话空间公平与多窗口余量” |
| `default_timeout` | int | 1800 | 用户定时任务继承时使用的有效默认秒数；不限制主对话托管的本地模型循环 |
| `completion_drain_timeout_seconds` | number | 1200 | 取消／异常收尾等待上界（秒），不等于任务时限或强制退出 |
| `timeout_survival_seconds` | number | 120 | 到期后的有限收尾期（秒）；可恢复业务任务保存结论并标记 `timed_out`，非恢复执行器自然完成才标记 `completed_after_timeout`；0 表示禁用收尾宽限 |

---

### web — Web 服务

覆盖全局 `global_config.yaml → web`。按对象深合并。

| 字段 | 类型 | 全局默认值 | 说明 |
|------|------|-----------|------|
| `max_concurrent_chats` | int | 3 | 单用户最大并发聊天数 |
| `max_pending_chats` | int | 5 | 聊天等待队列上限 |
| `pending_chat_timeout` | float | 30.0 | 排队超时（秒） |
| `sse_heartbeat_seconds` | float | 15.0 | SSE 业务静默期注释心跳间隔（秒）；覆盖全局值，有效范围 1～30，非法值回退 15 |

---

### message — 外部消息路由

覆盖全局 `global_config.yaml → message`。按对象深合并。

| 字段 | 类型 | 全局默认值 | 说明 |
|------|------|-----------|------|
| `max_workers` | int | 8 | 消息处理线程池大小 |
| `max_queued_messages` | int | 20 | 消息等待队列上限；0 为无界模式 |

---

### cron — 定时调度

覆盖全局 `global_config.yaml → cron`。按对象深合并。

| 字段 | 类型 | 全局默认值 | 说明 |
|------|------|-----------|------|
| `enabled` | bool | true | 是否启用 cron 调度器 |
| `token_retention_days` | int | 0 | 只读继承全局值，用户配置不能覆盖；缩短期限后已清理的旧计量无法自动找回 |
| `history_retention_days` | int | 7 | 只读继承全局值，用户配置不能覆盖；0 表示永久保留 |
| `session_idle_close_seconds` | int | 5400 | 只读继承全局值，用户配置不能覆盖；Web/App 数据会话默认空闲 90 分钟后归档 |
| `poll_interval` | int | 30 | 任务轮询间隔（秒） |
| `avoid_congestion` | bool | true | 是否启用 Provider 拥塞避免 |
| `congestion_threshold_ratio` | float | 0.2 | 拥塞阈值比例 |

`cron.token_retention_days`、`cron.history_retention_days` 与 `cron.session_idle_close_seconds` 都是全局专属字段：即使旧用户配置残留同名值，运行时也始终采用全局配置，用户配置不能覆盖。网页通过 `GET /api/global-config` 读取，通过 `PATCH /api/global-config` 保存；Merge Patch 的 `null` 会删除显式值并恢复默认值。`history_retention_days` 接受 0..3650，`session_idle_close_seconds` 必须是至少 3600 秒的整数；非法值会被拒绝且不会改写配置文件。后台维护每 5 分钟重新读取一次，无需重启 RuntimeHost。1.5.2 更新器仍只处理已定义的迁移边界；1.3.2 更新器只把 1.3.1 及更早安装中仍等于旧默认值 `86400` 的空闲阈值迁移为 `5400`，明确自定义的其他值保持不变。

---

### task_cron_system — 系统定时任务

按对象深合并全局 `global_config.yaml → task_cron_system`。刷新频率由 RuntimeHost 的全局配置统一调度；用户层只适合覆盖自己的模块执行超时。

| 字段 | 类型 | 全局默认值 | 说明 |
|------|------|-----------|------|
| `sense_update_rate` | int | 5 | 系统级感知刷新间隔；用户配置中的值不改变全局任务频率 |
| `expand_update_rate` | int | 30 | 三层拓展刷新周期的旧兼容别名，新嵌套键优先；用户配置不改变全局任务频率 |
| `module_update_timeout` | number | 120 | 当前用户拓展的单模块子进程超时（秒），最大 3600 |

---

### agents — 智能体上下文与压缩

覆盖全局 `global_config.yaml → agents`。按对象深合并，但系统 Cron 的两个宿主级调度字段除外。

| 字段 | 类型 | 全局默认值 | 说明 |
|------|------|-----------|------|
| `token_limit` | int | 1000000 | 显示窗口容量；模型未声明输入或窗口时的压缩容量兜底 |
| `context_compression_mode` | str | 未设置 | 主对话压缩模式；不受主对话 Auto 登记值影响的业务子智能体沿用原预算 |
| `max_active_context_tokens` | int | 384000 | 手动软上限；旧配置以 `0` 表示固定比例 |
| `token_compression_ratio` | float | 0.3 | 有效历史卡片压缩软目标；最终按实际缩减及完整请求容量验收 |
| `output_reserve` | int | 10000 | 上下文计算的输出余量，不是模型生成上限 |
| `compression_timeout_seconds` | number | 1800 | 一次完整压缩的总时长上限（秒），分片和重试不重置 |

旧的 `max_rounds`、`conserved_rounds`、`rounds_after_compression`、
`recent_full_rounds`、`enable_mid_context_compression`、`compression_max_attempts` 与
`context_engine` 不再读取或接受写入。历史上下文现由 CardStream 管理，不按对话轮次裁剪。

`important_memory_review_hours` 与 `daily_memory_review_time` 只允许在
`config/global_config.yaml → agents` 中配置。系统只创建一份全局时间表，任务到期后再按用户分别执行；在 `user_config.yaml` 中填写这两个字段不会创建用户专属调度，不应声明。

---

### 完整字段速查

#### 用户独有段（仅用户配置，全局不兜底）

| 配置组 | 主要字段 |
|--------|---------|
| `provider` | type, base_url, api_key, api_key_env, model, stream, reasoning_effort, input_modalities |
| `agent_models` | default, cheap, reasoning |
| `multimodal_models` | vision, image_generation, image_edit, audio_transcription, speech_generation, speech_to_speech, video_understanding, video_generation, file_understanding |
| `multimodal_routing` | vision |
| `knowledge` | use_shared, use_global |
| `skills` | shared_whitelist |
| `expand` | global_whitelist, shared_whitelist, prompt_injection |
| `perception` | global_whitelist, prompt_injection |
| `plugins` | whitelist |
| `task_plan` | auto_accept, auto_accept_on_timeout, auto_retry_on_fix |

#### 框架覆盖段（按对象深合并）

| 配置组 | 对应全局段 | 说明 |
|--------|-----------|------|
| `provider_runtime` | provider_runtime | 覆盖全局默认 |
| `tools` | tools | 覆盖（不含 enabled） |
| `history` | history | 覆盖 |
| `prompt` | prompt | 覆盖 |
| `memory` | memory | 覆盖 |
| `agent_runtime` | agent_runtime | 覆盖 |
| `web` | web | 覆盖 |
| `message` | message | 覆盖 |
| `cron` | cron | 覆盖 |
| `task_plan` | task_plan | 覆盖；`auto_retry_on_fix` 默认关闭，按对象深合并 |
| `task_cron_system` | task_cron_system | 覆盖 |
| `agents` | agents | 覆盖 |

---

### 白名单规则

所有白名单字段（`shared_whitelist`、`global_whitelist`、`whitelist`）遵循相同规则：
- **空数组 `[]`** = 全部启用
- **有值** = 只启用列出的项
- 白名单配置过滤主智能体的 Prompt 选择和知识检索，不收缩子代理 `agent-config.json` 已授予的能力

> 注意：这些白名单不控制子代理。子代理只服从各自 `agent-config.json`，不与主智能体策略求交集。

主智能体默认长任务：全局 `tools.max_iterations` 已移除，工具调用总数与模型请求轮数不设上限。网页运行限制不再提供该配置，旧字段的 PATCH 请求会明确拒绝。子代理使用自己的 `agent-config.json` 工具额度与 call/resume 段预算，不再读取全局旧字段。
