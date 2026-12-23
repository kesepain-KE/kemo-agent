# 正式测试套件

`tests/` 随源代码上传，是每次发布必须通过的发布红线。测试按业务领域组织，新增断言应放入
对应领域，避免把无关系统行为堆入单一“上帝测试文件”。

当前源码稳定版本以根目录 `version.json` 为准，不在测试入口另写版本号。
本次重点回归包括空间公平调度/共享 API 池、子代理完成屏障与超时续跑、Chat 自动兼容、
原生媒体装载、历史归档与标记、迁移备份及网页工作面板；测试中的旧版升级输入不是待替换的当前版本。
`contracts/test_release_versions.py` 用隔离副本验证版本门禁能拒绝遗漏的版本入口；
`deploy/test_documentation.py` 验证中英文 README 的快速开始及完整安装文档入口；
完整四渠道命令、发布前提和最新更新说明由对应专题承担，不要求 README 重复工程细节。
插件的 `plugin.yaml` 发现与 Schema、`origin: user` 更新/回滚保护、共享知识层保留，
分别由 `plugins/test_extended_plugins.py`、`update_restart/test_update_modules.py` 和
`deploy/test_deploy.py` 覆盖；部署器还对照全部内置插件验证独立 YAML 解析结果。

## 目录职责

- `contracts/`：稳定公共 API、Schema、目录布局和兼容性合同。
- `runtime/`：请求生命周期、状态机、并发、取消、恢复和错误路径。
- `storage/`：SQLite、文件持久化、迁移、事务和幂等行为。
- `deploy/`：独立部署器、Release 归档、四渠道命令、故障恢复和发布文档合同。
- `support/`：跨多个测试领域复用的夹具和测试辅助代码，不承载独立断言。
- `tests/template_tests/`：插件、子代理、拓展、消息、感知和技能六类模板的独立合同。

[异常处理策略登记](core/contracts/exception-policies.md) 按位置区分候选回退、等待、故障隔离和清理。修改异常分支时，同步核对登记与实际错误传播。

现有领域可渐进采用上述子目录，不为目录形式重复迁移仍然清晰且稳定的测试。

正式前端测试位于 `web/frontend/src/` 的 `*.test.ts` / `*.test.tsx`，通过 Vitest 运行。
长引导与任务计划覆盖完整文本保留、折叠恢复、取消／重试／批准操作，以及当前生产样式的
限高和滚动合同；源码断言应检查 `reference/styles/production.css`，不使用停用的旧样式代替。
实际滚动和视口内可操作性仍需浏览器验收，不能由 jsdom 的布局数据推断。

## 与开发期系统验收的边界

CardStream 上下文与持久化专项（2026-11-03）：

- `cards/test_store.py`、`test_control_plane.py` 覆盖 RAW 不可变、seq/事件幂等、版本冲突、
  软删除、旧历史隔离与维护认领。
- `cards/test_compaction.py` 覆盖请求前唯一自动压缩屏障、全历史 Token 目标、
  单份滚动摘要、候选验证和原子 VIEW 替换；失败保留原文、有效视图与计量。
- `cards/test_compression_budget_chain.py` 覆盖输出上限与输入预留衔接、摘要请求分片、
  共用 deadline/额外重试额度、临时摘要不提前提交、完整请求容量失败回滚、
  无收益自动压缩跳过、原生媒体计量与校准隔离、摘要消息封装/转义、失败响应 usage 及真实主调用预算。
- `web/test_prompt_accounting.py` 验证诊断、上下文窗口和请求屏障使用同一 Prompt 及原生工具 Schema 口径。
- `agents/test_subagent_input_capacity.py` 验证子代理的模型输出上限、完整输入预算及参数修复后的再次校验。
- `cards/test_runtime.py`、`test_runtime_completion.py`、`test_execution_failures.py` 覆盖
  动态尾部、异步结果自描述、引导投递、完成屏障、取消与迟到结果。
- `memory/test_memory_redesign.py` 验证候选分页待办与 RAW seq 游标：候选全部完成才推进，
  分批恢复不重复调用分析模型。测试均使用临时用户和假 Provider，不访问真实模型或用户库。

1.5.2 页面租约与子代理默认并行专项（2026-10-27）：

- `history/test_ordered_presence.py` 验证刷新释放、真实多窗口、跨进程乱序、
  BFCache 再激活、旧客户端保守兼容及 Web/App 来源隔离；CardStream schema 升级备份/回滚
  由 `persistence/test_sqlite_migration_safety.py` 独立覆盖。
- `agents/test_dispatch_defaults.py` 使用真实主工具循环、调度器和隔离假 Provider：
  同批五次缺省调用在首项完成前全部登记，容量三时真实重叠，不提前越过完成屏障；
  同时验证显式同步、特殊入口缺省、resume 和 list.default_wait。
- 前端 `sessionClient`、API、AppShell、子代理卡片及 i18n 测试覆盖每文档身份、
  有序 keepalive、页面恢复、关闭失败保留草稿、等待提交/排队区分和九语言完整性。
- 所有存储验收用临时用户，不初始化真实源码或部署用户库，不访问真实模型；
  最终必须构建 reference 生产入口并运行 UI 防回退检查。

1.5.2 预览态修复专项：

- `core/test_preview_runtime_safety.py` 以真实工具执行器和临时用户覆盖四类宿主异常、
  主/子代理出口、后台终态与 wait、压缩回滚、动态查询刷新及成功副作用防重。
- `core/test_runtime_import_boundaries.py` 每次启动独立解释器，检查 CLI/engine/
  conversation/history 及历史子模块的单独导入和正逆序导入，不依据复用解释器下的缓存。
- `provider/test_chat_profiles.py` 覆盖自动基础兼容及未知媒体/高级 reasoning 在 HTTP 前拒绝。
- 前端 `api/transport.test.ts`、`hooks/useSpeechRecognition.test.ts`、
  `utils/sessionDisplayName.test.ts` 覆盖真实请求错误边界、识别实例回收与共享命名；
  同时回归真实历史抽屉、只读归档和输入框。不通过测试删除生产 UI 或放宽断言。

1.5.2 子代理分段预算专项位于 `tests/agents/test_subagent_budgets.py`：
假模型/临时用户验证预算覆盖、不限次数仍受时长限制、额度停止保留用量与结论、
同任务多段续跑、内部重试不重置计数、软预警、guide/split 作用域与关联。
Shell 接管与跨 root 的 required 屏障继续在 `tests/core/test_shell_completion_notifications.py`
维护；前端预算停止及九语言合同在现有工作面板和 i18n 测试维护，不复制旧 UI。

`开发临时目录/test_kemo/` 是可选的本机隔离套件，不随仓库分发。真实 LLM、外部服务、设备或部署实例的验收应单独留证。不要从仓库根目录无参数收集临时目录中的历史副本。

## 运行

在仓库根目录使用安装了 `requirements-dev.txt` 的 Python。类型检查需要 npx；包含前端的本机验收先在
`web/frontend` 执行 `npm ci`。首次使用或共享工作树中有多项改动时先看计划：

```powershell
python -m tests.validation quick --dry-run
python -m tests.validation quick
python -m tests.validation standard --base origin/main
python -m tests.validation full
```

| 入口 | 执行范围 |
|---|---|
| `quick` | 开发反馈。已知改动跑相关快速合同；遇到需 Full 的文件，显示 `feedback` 和未覆盖路径数，只验证冒烟和已知部分。不能作为提交门禁。 |
| `standard` | 日常验收。静态改动按下表缩小；运行时代码保留核心、领域回归、进程停止、协议、模板、全局 Pyright 和存在的本机跨系统验收。 |
| `full` | 全部正式后端、前端测试与生产构建、打包预检；本机分发验收存在时使用本次构建作隔离安装验证。 |
| `core` | 不分析 Git，仅快速验证核心行为，适合有其他在途任务的共享工作树。不证明改动已完整覆盖。 |
| 领域名 | 显式专项：`context`、`shell`、`memory`、`cron`、`expansions`、`frontend`、`docs`、`readme`、`licenses`、`market`、`media`、`todo`、`task_plan`。只覆盖清单范围。 |

仅当全部变更落在以下白名单内，Standard 和 CI 才采用轻量范围（CI 模式 `scoped`），混改取并集：

| 变更 | 检查 |
|---|---|
| 指定 README | 文档、版本和测试边界合同。知识库、手册和智能体提示词不属于此类。 |
| 前端页面或样式 | Web 接口合同、Vitest、生产构建与发布树。明确的叶组件执行指定测试，其他已映射组件用 Vitest related 加指定测试；共享样式、删除文件、未映射前端模块回到全前端测试。 |
| 许可证静态快照 | 许可证与构建合同、许可证页面、生产构建与发布树；CI 另用 Windows 重建比对。依赖和锁文件改动仍为 Full。 |

Full 及选中 `tests/expand` 的标准验收还运行 `expand/global/kemo_bridge/tests`，
要求每个桥接测试模块至少有一项通过，且内置拓展更新清单合同通过。仅执行 `pytest tests` 不会覆盖独立桥接目录。
默认 `python -m pytest` 收集两个测试根；调度器与 CI 另启用 `tests.validation.pytest_gate`。
该插件为每项测试设置 300 秒诊断超时，长期运行和持久化用例为 600 秒；超时输出线程栈并终止该次测试进程。
显式设置 pytest 自身的 faulthandler_timeout 时不争用全局计时器。CI 的作业总限时仍然有效。
完整矩阵覆盖 Windows / Ubuntu 3.10、3.13 及 Ubuntu 3.12；静态分析以 3.13 为基准。

所有默认计划先校验 Python 语法、版本、仓库卫生、手册与差异格式。核心冒烟包含真实摘要决策后在新解释器中读取
同一空间的 512K、其他空间保持 384K、后续运行继承及换模型后的隔离。PTY 静默超时、真实进程退出和防重不以模拟时钟替代。

`quick` 和 `standard` 合并未暂存、暂存和未忽略的新文件；`--base REV` 额外纳入 REV 到 HEAD 的提交。
重命名按删除和新增两端匹配。规则见 [suites.yaml](validation/suites.yaml)。变更跨域取并集、目录包含的文件不重复运行。
Standard 和 CI 遇到未知范围、失效基线、调度器自身、共享基础设施、存储和权限等高风险改动保守升级 Full。
Quick 无法读取差异也走 Full；差异可读但覆盖不全时报告 `requires_full=true`，即使所选用例通过，也必须再跑 Standard 或 Full。
超长主循环和真实媒体资产上限用例在相应 Todo、媒体 Standard 和完整验收中保留，不用小样本替代。
干净工作树不等于 Git 失败。选择领域专项不会修改自动规则。

```powershell
python -m tests.validation core
python -m tests.validation context --report tmp/context-result.json
python -m tests.validation full --only shared_wire_contract --only template_contracts
python -m tests.validation full --only distribution_acceptance
```

每次执行在 `tmp/validation/` 下创建独立目录，默认保存 `report.json`、分阶段日志与测试 XML。
JSON 记录实际模式、计划、用例计数、最慢用例、失败位置和耗时，不内嵌完整输出。命令失败、超时、无测试结果或整阶段跳过均中止；
`--timeout` 是单阶段正有限秒数。修复后用可重复的 `--only` 指定阶段重跑，分发复验会先重建前端并检查发布树。
不复用旧报告放行。只有显式 Full 不分段、所有阶段通过且包含本机隔离分发验收，才标记本机 `release_ready`。
自动扩为 Full、专项、分段复验和无本机验收的检出都不能获得该标记。它不代表远端四组合、正式发布资格、浏览器或真实服务已验收。

根目录默认 pytest 只收集 `tests/`，避免临时副本和部署兼容入口被重复收集。需要手动复验时：

```powershell
python -m pytest tests -q --ignore=tests/contracts/kemo_v1
python -m pytest tests/deploy -q
python -m pytest tests/contracts/test_release_versions.py -q
python -m pytest tests/contracts/kemo_v2 -q
python -m pytest tests/template_tests -q
npm --prefix web/frontend test -- --maxWorkers=2
```

### CI 与发布边界

主工作流用相同规则计算测试范围。PR 取目标分支与检出提交的合并基线；push 使用事件 before，首推缺失基线时走 Full。
普通运行时改动跑 Ubuntu 3.13，按平台和兼容风险增补 Windows 3.13 或 Ubuntu 3.10；main 的运行时改动保留 Windows。
静态范围只跑一组 Ubuntu 后端合同，不启动无关的进程树、模板、协议、Python 类型和压力作业。
生产前端改动必须跑前端测试与构建。仅许可证相关变更或 Full 重建许可证。安全与离线保真工作流独立运行。
标签、手动执行、高风险或无法确定的范围走四组合 Full。发布前执行 Full，不以普通 main 绿灯替代发布资格验收。

非静态计划每个平台单独执行停止、普通后端、Kemo 2.0 协议与模板，避免重复收集。归档的 `kemo_v1` 不进入门禁。
全局 Pyright 固定为 1.1.414；Full、Shell 和并发防重测试文件相关改动保留同批防重 100 次。
`Validation result` 汇总计划及各任务状态，拒绝失败、取消和非计划跳过；每个计划都必须有通过的后端测试证据。
调整分支保护时应该以稳定汇总检查为准，而非要求每次都创建所有动态矩阵任务。

构建与预检按 [部署指南](../deploy/README.md) 执行。`python -B deploy/pack.py --check-release` 只校验打包输入；
正式资格另加 `--official`。两者都不代替安装、浏览器和真实服务验收。

## Kemo 2.0 固定协议制品

`tests/contracts/kemo_v2` 验证 Agent 权威协议模型、Schema、规则清单和最小 Fixture。Gateway
不复制一套 Python 模型，而是加载 Agent 构建的 `vendor/kemo_protocol-2.0.zip`，通过其
`tests/contracts/kemo_v2/test_artifact_contract.py` 校验 lock、Schema 和 Fixture 摘要。
当前只支持精确 `protocol_version="2.0"`，不提供 1.x shim。
Schema 生成只写入测试临时目录，再逐文件比对仓库冻结的 Schema、模型索引与摘要清单；
测试不得自动刷新冻结文件来掩盖漂移。协议制品和 Fixture 使用 LF，避免 Windows 检出改变字节摘要。

Agent：

```powershell
python -m pytest tests/contracts/kemo_v2 -q
python -m provider.protocol.spec.build_artifact E:\code\kemo-adapter-api\vendor
```

Gateway：

```powershell
python -m pytest tests/contracts/kemo_v2 -q
python -m tests --suite kemo-contract -q
```

协议模型、SSE、Asset、工具、多模态、Usage、Embedding、Rerank 或能力声明发生变化时，必须先
重建固定制品并让双仓摘要一致；禁止只改一侧、降低校验或恢复旧协议测试作为默认门禁。

默认长任务与一次性交付专项：`cards/test_unlimited_run.py`覆盖340次顺序调用、批量调用、原请求轮数上限与取消；`agents/test_subagent_budgets.py`验证子代理自身额度不再读取旧全局上限；`core/test_transient_inputs.py`覆盖Chat/Kemo上传、引导、inline与子代理循环、网络重试和安全历史；`web/test_prompt_accounting.py`对齐诊断页、上下文窗口与真实请求屏障估算。`core/test_long_task.py`和`web/test_plan_long_task.py`验证单Run终态与计划，不维护旧开关/跨Run续跑测试。
