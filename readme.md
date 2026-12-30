# kemo-agent

<p align="center">
  <img src="kemo-agent.jpg" alt="kemo-agent logo" width="200">
</p>

<p align="center">
  <strong>简体中文</strong> · <a href="README_EN.md">English</a>
</p>

<p align="center">
  <strong>面向新一代个人智能基础设施的本地多用户 Agent Runtime。</strong>
</p>

<p align="center">
  以 Kemo Tidal Engram 潮汐式生命周期记忆系统为核心，统一编排上下文、子代理、工具、环境感知、外部扩展与跨平台交互，<br>
  使智能体具备长期认知、持续演化、复杂任务调度与现实世界连接能力。
</p>

<p align="center">
  <a href="https://github.com/kesepain-KE/kemo-agent"><img src="https://img.shields.io/badge/version-3.2.0-blue" alt="version"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-green.svg" alt="license"></a>
  <a href="https://kesepain-ke.github.io/kemo-agent-doc/"><img src="https://img.shields.io/badge/docs-online-5966d9?logo=readthedocs&logoColor=white" alt="在线文档"></a>
</p>

> 只想先跑起来？[跳到快速开始](#快速开始)

---

## 快速开始

以下命令在 **3.2.0 Release 发布后**使用。支持 Python 3.10+；Windows 保存市场密钥需 Python 3.13+。引导程序固定到已审核提交，校验通过后才执行。

```powershell
# Windows（需 Python 3.10+）
$file = New-TemporaryFile
Invoke-WebRequest 'https://raw.githubusercontent.com/kesepain-KE/kemo-agent/19a24261f3faedeead1b4a39082c1244289b1c79/deploy/bootstrap.py' -OutFile $file.FullName
if ((Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash -ne 'a31851ae3693dab3df99d234a247529e58012f5aa5e3a00ac53c3cde92631c2d') { throw 'Bootstrap SHA256 mismatch' }
python $file.FullName --platform windows --version 3.2.0
if ($LASTEXITCODE) { throw 'Install failed' }
& "$env:USERPROFILE\.kemo-agent\deploy\deploy.cmd" start
```

打开 http://127.0.0.1:1357 ，首次进入会引导配置模型服务与用户。

其他方式：[Linux](https://kesepain-ke.github.io/kemo-agent-doc/guide/installation#linux) ·
[npm](https://kesepain-ke.github.io/kemo-agent-doc/guide/installation#npm) ·
[Docker](https://kesepain-ke.github.io/kemo-agent-doc/guide/installation#docker) ·
[源码](https://kesepain-ke.github.io/kemo-agent-doc/guide/installation#源码安装) ·
[完整安装文档](https://kesepain-ke.github.io/kemo-agent-doc/guide/installation)

从 Git 源码安装的用户，停掉 Web 和独立任务后，在安装目录运行 `python update.py`。
向导会先列出改动和备份范围；正常更新按回车即可，默认保留现有配置，只补新增项。
也可用 `python update.py --dry-run` 先预览。能力市场库、用户安装数据和普通文本日志
不进入更新快照，升级前请另行备份。Release、npm 和 Docker 安装沿用各自的更新入口。

---

## 如果每次对话都不必重新认识

很多智能助手只存在于当前窗口。

窗口关闭，关系也随之归零。你的偏好、正在推进的事情、曾经做过的决定，以及那些反复强调的重要细节，都可能在下一次见面时失去踪迹。

kemo-agent 想做另一种智能体。

它不把每次交流视为孤立的问答，而是把与你相处的时间连成一条延续的线。今天讨论过的目标，可以在明天继续；几周前留下的计划，可以在需要时重新被提起；那些真正重要的信息，会逐渐成为它理解你的背景。

它不是只会回答问题的窗口，更像是一间由你掌管的个人智能工作空间。

---

## 记忆如潮

人的记忆从来不是一座堆满原始记录的仓库。

有些话只在当时重要，潮水退去后便安静淡出；有些事情被反复提起，在一次次涨落中留下更清晰的痕迹；还有一些人与决定，即使经过很久，也依然值得被认真记住。

这正是 **Kemo Tidal Engram（潮汐记忆）** 想带来的体验。

kemo-agent 不追求机械地记住一切，而是希望在漫长的使用过程中，逐渐分辨什么与你有关、什么仍然重要、什么应当在恰当的时候重新浮现。

你也始终拥有查看、补充和修正记忆的权利。记忆不是隐藏在黑箱里的判断，而是你与智能体共同维护的一部分。

> 潮汐会带走短暂的回声，也会把真正重要的东西留在岸上。

---

## 它可以陪你做什么

| 场景 | kemo-agent 带来的体验 |
|---|---|
| 日常交流 | 延续你的表达习惯、偏好与长期关注点，不必反复交代背景 |
| 记忆沉淀 | 重要的信息自然留存、反复提及的加深印象、不再需要的安静淡出 |
| 复杂任务 | 把模糊目标整理为清晰计划，持续跟进步骤与结果 |
| 长期项目 | 保留关键决定、未完成事项与阶段变化，随时接续工作 |
| 定时守候 | 在约定时间执行任务、整理信息或发送提醒，你不在线时也会按时醒来 |
| 知识协作 | 使用属于个人或团队的资料，让回答贴近真实工作环境 |
| 深度思考 | 面对复杂问题时自动投入更多思考，简单问题则快速响应 |
| 子代理协作 | 把整理记忆、规划步骤、定时调度等专门判断交给擅长的子代理处理 |
| 外部连接 | 从网页、命令行或消息平台与同一位智能体保持联系 |
| 文件往来 | 接收用户资料，整理智能体生成的结果与临时文件 |
| 状态感知 | 汇集已授权的信息来源，让智能体了解当下环境 |
| 能力扩展 | 按需要增加新的工具、技能、感知来源与外部连接 |

这些能力并不是彼此孤立的功能入口。它们共同服务于同一个目标：让智能体能够理解正在发生什么，并把事情持续向前推进。

---

## 一处完整的个人智能工作台

kemo-agent 的网页端围绕真实使用过程组织，而不是只提供一个输入框。

你可以在其中：

- 与智能体进行流式对话，并在运行过程中追加文本、图片、音频、视频或文件引导；
- 搜索、切换、保存和管理历史对话；
- 查看与编辑记忆，维护长期认知；
- 管理个人、共享与全局知识；
- 创建、批准、暂停和继续任务计划；
- 安排一次性或周期性的定时任务；
- 查看工具、技能、感知来源与扩展能力；
- 管理上传文件、生成结果与临时内容；
- 检查外部消息连接和当前运行状态；
- 为不同用户保留彼此独立的资料与工作空间。

对话再长，也不需要一次加载全部历史。网页只呈现最近的内容，需要回顾时再向上加载，让长期交流保持轻盈。

<p align="center">
  <a href="template/readme-screenshots/chat-home.png"><img src="template/readme-screenshots/chat-home.png" alt="对话首页" width="49%"></a>
  <a href="template/readme-screenshots/tools-and-skills.png"><img src="template/readme-screenshots/tools-and-skills.png" alt="工具与技能" width="49%"></a>
  <br>
  <a href="template/readme-screenshots/token-usage.png"><img src="template/readme-screenshots/token-usage.png" alt="运行诊断：Token 消耗" width="49%"></a>
  <a href="template/readme-screenshots/runtime-logs.png"><img src="template/readme-screenshots/runtime-logs.png" alt="运行诊断：终端日志" width="49%"></a>
</p>

---

## 同一个智能体，不止一个入口

你可以在浏览器里与它长谈，也可以在命令行中快速处理本地事务，或从已经连接的消息平台发来一句话。

入口可以改变，但用户身份、历史关系、记忆与已授权资源仍然属于同一个人。kemo-agent 希望减少“换个平台就要重新认识一次”的割裂感，让智能体真正成为一个持续存在的个人入口。

定时任务同样属于这段连续关系。你不在线时，它仍可以在约定时间醒来，完成被托付的事情，并留下可回看的结果。

---

## 复杂的事情，也可以慢慢完成

面对多步骤目标，kemo-agent 可以先与你确认计划，再开始行动。

你能够看到任务正在推进到哪里、已经完成了什么、还剩下什么；也可以在执行途中暂停，重新考虑方向，再决定是否继续。

它强调的不是脱离用户控制的“全自动”，而是可理解、可干预、可继续的协作过程。

有些事情适合当场完成，有些事情需要跨越多轮交流，还有些事情应当留给未来某个时间。kemo-agent 尝试让这三种节奏自然地存在于同一处工作空间中。

---

## 属于你的数据，也应当由你掌管

kemo-agent 坚持本地优先。

对话、记忆、知识、任务与用户文件由你的工作空间管理，可以查看、备份和迁移。不同用户之间保持清晰边界，哪些资源能够被使用，也由用户自己决定。

项目不会承诺任何模型服务都天然私密。实际发送给外部服务的内容取决于你选择的服务、配置与授权范围。kemo-agent 所做的是把选择权和可见性尽可能交还给使用者。

---

## 我们希望它成为什么

kemo-agent 并不试图成为一个无所不能、替用户做出所有决定的系统。

它更希望成为一种稳定的个人智能基础：

- 相处越久，越理解你的习惯与边界；
- 面对复杂任务时，先与你达成共识；
- 需要行动时，清楚展示过程与结果；
- 需要等待时，记得在未来继续；
- 能力不断增加，但控制权始终属于用户；
- 即使更换模型或连接方式，属于你的资料仍然可以留下。

真正长期的智能关系，不应依赖一次精彩的回答，而应来自无数次可靠、克制且连续的协作。

---

## 当前状态

只有 `main` 及其对应的版本标签用于正式发布。开发分支可以同版本，判断来源请核对构建清单中的渠道、分支及提交 SHA。

当前版本 `3.2.0`，兼容 Kemo 网关 `2.3.0`。

首次建档选择陪伴或工作模式；非交互初始化使用 `--yes --profile companion` 或 `--yes --profile work`，Docker 首次建档设置 `KEMO_MEMORY_PROFILE`。升级前请停写、备份档案并阅读[记忆恢复限制](run/memory/lifecycle.md)。

3.2.0 将 CardStream 升级至 v13：`usage_events` 新增归因列，`usage_detach` 只在会话清除换代时解绑用量。工具层统一到新的模型工具契约，工具审批退为预留接口。升级前请停写并备份，旧版程序不能直接打开升级后的历史库。

2.0.0 是破坏性更新：CardStream、YAML 配置与模块热加载、真实路径知识库。3.0.0 继续升级存储与初始化合同：CardStream v10、记忆 schema v6，以及首次建档必须选择陪伴或工作模式。旧版程序不能直接打开新数据库，升级前须停写备份，并一起保留记忆控制水位。
完整变更与功能清单见 [Releases](https://github.com/kesepain-KE/kemo-agent/releases)
与[文档站](https://kesepain-ke.github.io/kemo-agent-doc/)。

---

## Kemo 生态

kemo-agent 不是一座孤岛。围绕它，还有几个独立维护、通过稳定协议协作的项目，共同构成 Kemo 生态：

- [kemo-adapter-api](https://github.com/kesepain-KE/kemo-adapter-api)
  Kemo Provider Gateway：当前兼容基线为 `2.3.0`，使用已确认的 Kemo 2.0 线路协议。它统一多厂商模型的发现、流式响应、工具调用、能力声明、多模态 Asset 与 Token 计量，为 kemo-agent 提供一致的模型服务边界。

- [kemo-graph](https://github.com/kesepain-KE/kemo-graph)
  知识图谱与 RAG 检索项目，可外挂为 kemo-agent 的超级文档站：注册文档库后，通过 `expand_call` 按需查询、同步与维护，不替换框架内置的知识库与记忆。

- [kemo-agent-app](https://github.com/kesepain-KE/kemo-agent-app)
  kemo-agent 的 Android 生态客户端。新版通过 `kemo_bridge` 的设备通道（HTTP/SSE/WebSocket）使用对话、任务、文件和运行状态；需要在桥接管理台注册设备，并使用对应的 peer ID 与密钥。旧版客户端凭据不能用于新版桥接。

- [kemo-agent-doc](https://github.com/kesepain-KE/kemo-agent-doc)
  kemo-agent 的 VitePress 文档站：安装、配置、使用与扩展开发指南，已部署为 [在线文档](https://kesepain-ke.github.io/kemo-agent-doc/)。

### 其他项目

- [votx-agent](https://github.com/kesepain-KE/votx-agent)
  独立维护的 Agent 项目，与 kemo-agent 不存在继承关系。

---

## 主要维护者

[@kesepain](https://github.com/kesepain-KE)

---

## 参与贡献

你最希望 Kemo 替你接手哪件事？如果它已经能做一半，剩下哪一步还得你亲自来？

欢迎从自己的使用经历说起。即使不写代码，也有很多方式参与：

- **反馈问题或建议**：在 [GitHub Issues](https://github.com/kesepain-KE/kemo-agent/issues) 里说说你想做什么、实际发生了什么，以及你希望 Kemo 怎么做。如果遇到报错，请尽量附上版本、运行环境和复现步骤。分享截图或日志前，记得隐去个人信息和密钥。
- **分享技能或能力包**：如果你把一件常做的事整理成了技能，或为 Kemo 接入了新的工具和服务，欢迎分享它的用途、使用示例和所需权限。
- **改进文档或代码**：从修正一处容易误解的说明，到为框架增加新能力，都欢迎提交 Pull Request。

[贡献指南](CONTRIBUTING.md) · [私密安全报告](SECURITY.md)

提交 Pull Request 时，请先 Fork 本仓库并创建分支，完成修改和相应验证，再说明改了什么、为什么改，以及如何验证。

---

## 开源协议

本项目基于 [Apache License 2.0](LICENSE) 开源。
