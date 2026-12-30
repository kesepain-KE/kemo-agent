# kemo-agent 项目介绍

## 项目定位

kemo-agent 是面向个人智能基础设施的本地优先、多用户 Agent Runtime。它不是只保存当前窗口
上下文的聊天壳，而是把对话历史、长期记忆、知识、工具、子代理、任务计划、定时调度、感知、
拓展和多入口交互组织成持续存在的用户工作空间。

当前稳定版本为 `3.2.0`（源码定档），兼容基线保持 `kemo-adapter-api 2.3.0`、
`kemo-graph 1.6.0` 和 Kemo 2.0。版本号、各组件版本和兼容网关基线以根目录 `version.json`
为准。本文只保留最新版更新说明；长期有效的实现合同请阅读对应专题文档。

项目的核心目标是：

- 让对话在不同时间和入口之间保持连续；
- 让数据、授权和运行状态由部署者掌管；
- 让复杂任务可规划、可暂停、可继续、可回溯；
- 让能力通过明确合同扩展，而不是把所有逻辑堆入对话主循环。

## 最新版更新说明

### 3.2.0（源码定档）

工具层完成一轮契约收敛：file、shell、network 与全部内置插件统一到新的模型工具契约，模型可见 Schema 描述精简，契约结果字段与嵌套超时设置补齐。工具审批退为预留接口，执行路径不再按返回值拦截，也不捕获异常转成错误码。

执行归因贯通根执行标识，工具执行与用量建立双向关联，并补齐重放决策表与回归测试。隐藏会话保留用量归因，只有在清除换代时才解绑。CardStream 升到 v13：`usage_events` 新增归因列，`usage_detach` 触发器的清理范围收窄到换代。

Web 与 Shell 的运行控制继续收紧：强制停止会话时保留持久后台 Shell，停止确认与结果回执的竞态已消除。能力市场安装代理获得完整权限并注入问卷答案。

沿用 3.0.0 的记忆 schema v6 和首次建档的陪伴或工作模式选择。升级前应停写并备份，记忆控制水位须与库一起核验。源码定档不代表已发布。

以下继续沿用 2.0.0（2026-11-07 再次定档）的兼容基线：

- 插件权限按 `read`、`write`、`delete`、`external` 在本地判定，并可由用户配置过滤。
- 文件搜索与网络搜索参数采用单一语义；旧值直接拒绝。
- Kemo Graph 工具拆分为只读和写入两个入口。
- SKILL 参数说明不再重复工具 JSON schema。

2.0.0 将 CardStream 上下文和存储链路、YAML 配置、感知与拓展热加载、真实路径知识库及其复制粘贴交互
统一纳入 2.0.0 破坏性更新基线。旧历史窗口、分类索引及旧模块清单不作为新版运行合同；具体规则见下文。
源码定档与分支提交不代表 Release、npm 或 GHCR 产物已经发布。

## 核心能力

### 潮汐式生命周期记忆

Kemo Tidal Engram 记忆系统把记忆分为七天、一个月、半年和永久四档。用户历史中的可回溯
证据通过完整短语优先、带覆盖率门槛的多关键词搜索定位已有碎片；确认语义一致后复用稳定
文件名，使临时记忆每日最多加权一次。达到阈值后晋升，未达到阈值的过期内容淡出。

热画像是可重建视图，不是第五个记忆层。默认从临时三层和永久层取材，受用户取材列表和记忆模式约束。取材与分层全文注入相互独立，不能反向加权。
系统按版本注入完整段落，在动态尾标出不可使用的段号。默认注入预算和输出硬限各 24000 字符。

### 长对话与上下文压缩

CardStream 在每用户 cards.sqlite3 保存不可变 RAW 与可变 VIEW。主 Provider 请求前冻结
一致快照并检查容量；超过有效输入上限的 80% 时，将最旧连续历史压缩为结构化滚动摘要。
压缩目标以历史自身 Token 为基数（默认 30%），固定 Prompt 和动态尾部不被压缩。
全部历史卡片都允许摘要吸收，原始正文、引导、工具调用与结果始终保留。

任务计划、感知和拓展数据作为动态尾部，在每次请求前读取最新可用状态，不写入历史卡片。
工具执行状态与卡片是否仍有效独立，长工具可继续后台运行；有未完成工具或待处理事件时，
模型正文不能使整合提前完成。

Web 历史按 integration_id 与 seq 从 RAW 分页投影。删除/清空保留 RAW 并失活前台身份，
旧身份不能被迟到写入复活。新引擎不读取、迁移或删除用户旧历史文件。

### 默认长任务

主智能体从用户输入到最终正文默认持续执行，不设工具调用总次数或模型请求轮数上限。
网页不再提供长任务开关；同一个Run与整合持续承接工具结果、运行中引导和必要后台完成通知。
任务满足完成屏障后才发送终态，取消、失败、计划批准边界与partial保留各自的真实语义。

### 三层知识库

知识分为：

- `knowledge/global/`：框架级公共知识；
- `knowledge/share/`：跨用户共享资料；
- `users/<user>/knowledge/`：用户私有资料。

知识库文件不自动进入 System Prompt；全局专题入口列在 `agents.md`，正文通过获准工具按需读取。
Kemo Graph 是可选的侧载超级文档站，只有用户明确要求时才查询、同步或整理，不接管本地知识和记忆。

网页知识库按真实硬盘路径展示用户、共享、全局三层目录，可折叠浏览和直接管理文件；
不使用分类标签。全局架构与文档入口集中在根目录 `agents.md` 的场景索引，正文按需读取。

### 工具与技能

`plugins/` 是唯一能注册 Provider function call 的目录。每个插件使用 `SKILL.md` 描述操作规则，
由 `plugin.yaml` 声明 Tool Schema 和归属，并由本地 Python 入口执行。

长时间后台任务应由专门工具先启动，再使用 `wait_for_condition` 等待可靠的 PID、路径或端口
条件；最长等待 7200 秒，条件满足立即返回。等待超时只代表条件尚未满足，不等同于后台任务
失败。插件可声明最多 30 秒的外层看门狗清理宽限，但不得借此增加实际业务期限。

技能只提供可复用指令，不注册工具。共享技能位于 `skills/`，用户技能位于
`users/<user>/user_skills/`。Web 支持安全上传技能 ZIP 并递归发现 `SKILL.md`。

### 子代理

内置子代理包括：

- `general_worker`：在当前用户授权范围内承接通用执行，禁止再次委派；
- `history_summary`：后台历史标题/摘要；
- `memory_temporary_important`：临时重要热视图维护；
- `self_improve`：只提记忆候选；权重和晋升由宿主决定；
- `task_plan`：任务计划生成；
- `time_plan`：定时任务参数规划。

用户可以在 `users/<user>/agents/` 创建自己的子代理。每个子代理拥有独立 Prompt、模型档位、
工具白名单、知识权限、超时和取消信号，不继承主智能体全部权限。
并行协作、仅结论交付、超时续跑和对话空间公平调度见 `knowledge/global/runtime/agent-task-coordination.md`；
网页观察详情不会增加主模型上下文中的工具轨迹。

### 任务计划与定时任务

任务计划创建后，创建它的当前主智能体 Run 会在同一会话边界强制收束；同一 Provider 响应中
排在创建工具之后的调用不会执行。计划存储仍按用户集中管理，但 Prompt 注入、主智能体管理
工具和 Web/App 起跑都会校验 `source + session_id`，因此 A 对话不会把计划或暂停状态传播给 B 对话。

任务计划支持创建、审批、逐步执行、暂停、继续、失败和取消；Web 中的引导与计划详情在各自
内容区内部滚动。计划、步骤与依赖存入用户级 SQLite。

定时任务使用北京时间，支持一次性和周期性规则。RuntimeHost 负责 Cron 扫描、系统维护、
历史摘要、任务计划调度和消息路由。

### 感知、拓展和外部消息

- 感知：从已授权数据源单向采集状态并注入 Prompt；
- 拓展：提供状态摘要和显式操控入口；
- 外部消息：把 Telegram 等平台适配为统一消息传输合同；
- Kemo 网关状态拓展：只读查看已配置网关运行状态；
- Kemo Graph 拓展：连接用户注册的内置或绝对路径 Library。

这些模块采用“最小框架合同 + 内部自由工作区”。模块可以很小，也可以包含完整工程，但必须
遵守清单、入口、权限、超时和输出协议。

### 多模态

首次输入和运行中引导都可携带图片、音频、视频和普通文件。Kemo 协议根据模型能力和 Asset
API 处理已支持模态；Chat 兼容协议保留图片直传链路，其余资产通过专用多模态或文件工具处理。
`attach_media` 可在工具取得文件后将其排入下一次原生请求；它与委托专用模型分析的
`multimodal` 是不同入口。装载队列、授权范围与实际发送状态见 `knowledge/global/modules/plugin-development.md`。
文件理解专用模型通过用户配置 `multimodal_models.file_understanding` 指定，调用
`multimodal(action="analyze_file")` 返回文档分析、摘要或问答；仅 Kemo 模式可用，
实际文件格式取决于所选模型和网关适配器。未配置时保留 `file` 工具读取。

### Web 正文内联组件

Web 回复可以在自然语言段落之间直接镶嵌 `kemo-widget` 声明式组件。内置目录覆盖卡片、指标、图表、
表格、时间线、标签页、折叠、差异、日程、看板，以及市场常见的组合 UI、位置示意、影音播放器、
文件列表、商品网格、订单摘要、投票和评分。组合 UI 进一步提供卡片/列表/行列布局、Markdown、图标、
图片、按钮、日期、选择、输入、复选、单选、滑杆和开关节点。

组件交互只改变当前组件本地状态；只有用户明确点击后，按钮、表单、投票或评分才能产生回填输入框、
发送纯文本或复制文本三种有限动作。媒体和文件只引用站内根相对 URL，位置组件不加载第三方地图瓦片，
订单组件不支付或调用商户 API。完整协议与兼容规则见 `knowledge/global/web/inline-widgets.md`。

### Provider 双模式

Kemo 协议是第一优先级的原生链路，提供 Asset API、SSE 续传、统一 Usage 和幂等取消。Chat
Completions 兼容模式面向第三方 OpenAI 兼容服务，默认净化未声明的思考控制与 metadata，
并支持显式厂商字段映射、思考别名和真实签名状态续接；DeepSeek 使用 adapter 内的专用策略。
流式工具调用支持宽容聚合，截断调用不可执行。传输层每次只发起一次 HTTP 交换，
由统一运行级规则决定重试；工具不支持时明确报告。两种模式在一次 Run 内固定，
不自动互相回退。细节见 `knowledge/global/runtime/provider-reliability.md`。

### 多入口

同一用户可以通过：

- Web；
- `cli.py`；
- 外部消息平台；
- Cron/任务计划；
- 框架内部维护任务

访问同一历史、记忆和已授权资源。入口不同，不代表创建新的用户身份。

App 桥接在重启恢复时可以按设备 ID 查询该设备的全部活动 Run，再按明确的 `session_id` 读取快照和
继续事件流；没有设备或会话范围的查询会被拒绝，避免把一个用户的所有运行无范围暴露给客户端。

## 本地数据与隐私边界

kemo-agent 本地管理对话、记忆、知识、任务和用户文件。不同用户使用独立工作空间，主配置和
模块白名单决定可使用的资源。

本地优先不等于模型请求永不离开机器。发送给外部 Provider 的 Prompt、历史片段、附件和工具
结果取决于用户选择的服务、模型能力和授权范围。部署者应同时审查 kemo-agent 配置和上游服务
隐私政策。

凭据通过 `kemo.yaml`、用户配置或运行环境提供，不应写入知识库、记忆、日志、回复或 Git。

## 环境要求

按安装渠道区分：

- Windows/Linux Release 部署：Python 3.10+；Linux 需要可用的 venv/ensurepip，应用依赖仍需安装；不要求 Git/Node.js。
- npm：Node.js 18+、npm、Python 3.10+ 与可用的 Python 虚拟环境。
- Docker：Docker Engine 与 Docker Compose，宿主无需安装 Python/Node.js。
- 源码部署：Python 3.10+、Git、Node.js/npm；只有源码前端构建才要求 Node.js。

Release 带预构建前端。完整渠道选择、日常操作和发布合同见 `knowledge/global/release/deployment-and-release.md`。

## 获取与首次部署

### 一键部署

当前定档源码版本为 3.2.0；下列一键命令只有在对应远程产物实际发布后才可直接使用。原生安装依赖 Release 的
`kemo-agent-release-<version>.zip` 与校验文件；npm/Docker 各自需要发布包/镜像，推送代码本身不等于发布。

Windows PowerShell：

```powershell
$file = New-TemporaryFile
Invoke-WebRequest 'https://raw.githubusercontent.com/kesepain-KE/kemo-agent/19a24261f3faedeead1b4a39082c1244289b1c79/deploy/bootstrap.py' -OutFile $file.FullName
if ((Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash -ne 'a31851ae3693dab3df99d234a247529e58012f5aa5e3a00ac53c3cde92631c2d') { throw 'Bootstrap SHA256 mismatch' }
python $file.FullName --platform windows --version 3.2.0
if ($LASTEXITCODE) { throw 'Install failed' }
python "$env:USERPROFILE\.kemo-agent\deploy\deploy.py" start
```

Linux：

```sh
file=$(mktemp) && curl -fsSL 'https://raw.githubusercontent.com/kesepain-KE/kemo-agent/19a24261f3faedeead1b4a39082c1244289b1c79/deploy/bootstrap.py' -o "$file" &&
python3 -c 'import hashlib, pathlib, sys; sys.exit(0 if hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest() == "a31851ae3693dab3df99d234a247529e58012f5aa5e3a00ac53c3cde92631c2d" else "Bootstrap SHA256 mismatch")' "$file" &&
python3 "$file" --platform linux --version 3.2.0 --yes
python3 "$HOME/.kemo-agent/deploy/deploy.py" start
```

npm：

```sh
npm install -g https://github.com/kesepain-KE/kemo-agent/releases/latest/download/kemo-agent-npm.tgz
kemo
```

Docker（在固定专用目录中执行，不覆盖已有 Compose 文件）：

```sh
curl -fsSL https://raw.githubusercontent.com/kesepain-KE/kemo-agent/main/deploy/docker/docker-compose.yml -o docker-compose.yml && docker compose up -d
```

原生脚本只安装，首次 `start` 才调用原初始化向导；可以先下载脚本审查再执行。
安装根默认位于用户主目录 `.kemo-agent`（Docker 为 `/data`），不能接管开发仓库或其他渠道安装。

### 源码部署（开发者）

```bash
git clone https://github.com/kesepain-KE/kemo-agent.git
cd kemo-agent
python setup.py
```

`setup.py` 引导依赖安装、环境配置、前端构建和用户创建。非交互部署必须显式选择记忆模式：

```bash
python setup.py --yes --profile companion
# 或 python setup.py --yes --profile work
```

可选参数包括：

- `--skip-deps`：跳过 Python 依赖安装；
- `--skip-web`：跳过前端构建。

跳过步骤后，部署者需要自行完成相应依赖或构建。

## 用户创建

setup 可在首次部署中引导创建用户，也可以独立运行：

```bash
python user_create.py
```

用户目录包含配置、人格、历史、记忆、知识、技能、拓展、子代理、上传和下载空间。完整结构见
`knowledge/global/engineering/knowledge-and-user-data.md`。

## 启动 Web

下面是源码安装入口。Release 安装应使用安装根内 `deploy/deploy.py start`，npm 使用 `kemo`，
Docker 使用 `docker compose up -d`，不要绕过各渠道的运行锁与初始化入口。

```bash
python start_web.py
```

默认监听端口为 1357：

```text
http://127.0.0.1:1357
```

如果默认端口被占用，启动器会在有限范围内尝试后续端口。也可以显式指定：

```bash
python start_web.py --host 0.0.0.0 --port 1357
```

开放局域网或公网监听前必须配置认证、TLS 反向代理、防火墙和可信代理边界。

### Web 认证

Web 认证支持：

- `WEB_ACCESS_TOKEN`；
- `WEB_USERNAME` + `WEB_PASSWORD`；
- `WEB_SESSION_SECRET`；
- 登录失败限流和可信反向代理配置。

用户名和密码必须同时配置或同时留空。详细字段、优先级和安全规则见 `knowledge/global/engineering/configuration-reference.md`。

## 命令行入口

```bash
python cli.py
```

CLI 复用核心对话引擎和用户数据，不是另一套独立历史系统。需要后台 Cron、消息路由和维护任务
时，应通过 RuntimeHost 入口运行，而不是假定一次性 CLI 进程会永久驻留。

## 更新与重启

先识别安装渠道，停止应用后再更新；不能交替使用两个更新器管理同一个安装：

- Windows/Linux：使用安装根内 `deploy/deploy.py check` / `update --yes`，再 `start`。
- npm：先 `npm install -g https://github.com/kesepain-KE/kemo-agent/releases/latest/download/kemo-agent-npm.tgz`，再 `kemo`；`kemo update` 只使用本机分发包版本。
- Docker：在同一项目中 `docker compose stop` → `docker compose pull` → `docker compose up -d`；禁止以 `down -v` 更新。
- 源码：使用下面原业务更新器，仍支持 core/agents/plugins/web 板块。

安装根、完整可复制命令、恢复与数据边界见 `knowledge/global/release/deployment-and-release.md`。

**以下仅描述源码更新器：**

```bash
python update.py
```

根目录 `update.py` 是兼容入口，实际逻辑集中在 `update/` 包。更新器支持按 core、agents、
plugins、web 四个板块同步，使用单实例锁、远程源码一致性校验和失败恢复，并保护用户数据、
配置、Cron 运行状态、运行时数据库和模块派生存储。全量更新会同时检查根版本和四个组件版本，
不允许隐式降级；输出到终端或 CI 的仓库 URL、配置差异和错误信息会先脱敏。详细规则见
`knowledge/global/release/version-and-update-modules.md`。

`restart.py` 是 Web 受控重启辅助入口，一般由 Web API 调用，不建议把它当作常规手工启动命令。
重启后新进程会重新读取 `kemo.yaml` 和磁盘配置。

## 常用目录

| 路径 | 内容 |
|------|------|
| `run/` | 12 个领域子包；`engine.py` 为总门面，`__init__.py` 保持懒加载 |
| `provider/` | Kemo 与 Chat Provider 实现 |
| `web/` | FastAPI 后端和 React 前端 |
| `agents/` | 内置子代理 |
| `plugins/` | Provider 可调用工具 |
| `sense/` | 全局感知 |
| `expand/global/` | 全局拓展 |
| `skills/` | 共享技能 |
| `knowledge/global/` | 框架级知识库，按 `overview/`、`engineering/`、`runtime/`、`modules/`、`web/`、`release/` 存放专题 |
| `users/<name>/` | 用户私有工作空间 |
| `template/` | 模块和用户创建骨架 |
| `deploy/` | 四渠道 Release 部署、事务更新、恢复、打包和渠道入口 |
| `tests/` | 会上传的正式发布红线，按领域及 contracts/runtime/storage 职责组织 |
| `tests/deploy/` | 独立部署器、Release 归档、四渠道命令与文档一致性的正式测试 |
| `tests/template_tests/` | 六类模块创建后合同验收 |
| `开发临时目录/test_kemo/` | `.gitignore` 排除的本机系统/集成补强；其中 deployment_distribution 负责真实打包和隔离安装，不与正式测试重复断言 |

`run/` 的公开调用只允许从 `run.<领域>` 入口导入；顶层只保留懒加载的 `run/__init__.py` 和
`run/engine.py` 总门面，不再维护旧平铺模块或平行兼容层。项目架构导航见根目录 `agents.md`。

## 关键入口

| 文件 | 用途 |
|------|------|
| `start_web.py` | 启动 RuntimeHost、FastAPI 和前端 |
| `cli.py` | 命令行对话 |
| `setup.py` | 首次部署 |
| `user_create.py` | 用户创建与管理 |
| `update.py` | 源码安装的更新薄入口；实际实现位于 `update/` |
| `deploy/deploy.py` | Release 安装的统一 install/update/check/recover/init/start 入口 |
| `deploy/pack.py` | 从主框架版本生成 Release ZIP、npm 暂存目录和 Docker 构建上下文 |
| `restart.py` | Web 受控重启辅助进程 |
| `version.json` | core/agents/plugins/web/all 版本 |

## 扩展开发入口

| 需求 | 文档 |
|------|------|
| 开发工具插件 | `knowledge/global/modules/plugin-development.md` |
| 创建技能、子代理、感知、拓展或外部代理 | `knowledge/global/modules/module-development.md` |
| 创建消息平台适配 | `knowledge/global/modules/external-message-route-creation.md` |
| 理解整体运行方式 | `knowledge/global/overview/architecture-overview.md` |

## 相关项目

- `kemo-adapter-api 2.3.0`：当前网关兼容基线，使用精确 Kemo 2.0 线路协议；
- `kemo-graph`：可选知识图谱和大型文档 Library 服务；
- `kemo-agent-doc`：面向用户的独立文档站；
- `votx-agent`：独立维护的 Agent 项目，与 kemo-agent 不存在继承关系。

这些项目可以协作使用，但 kemo-agent 的本地历史、记忆、知识和主对话能力不应因可选项目未启动
而整体失效。

## 开源协议

kemo-agent 使用 Apache License 2.0。使用、修改、分发和 NOTICE/声明要求见
`knowledge/global/overview/open-source-license.md` 与仓库根 `LICENSE`。
