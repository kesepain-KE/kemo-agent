# 更新模块功能说明

源码安装使用 `python update.py` 打开终端更新向导，`python -m update` 是等价入口。普通更新在看过计划后按回车即可；覆盖本地修改、替换配置或缩短日志保留期都不是回车默认项。

本文只说明当前更新器行为，不保存发布历史、版本变更记录或单次审计结论；当前版本以根目录 `version.json` 为准。

## 先选择更新入口

当前代码稳定版本为 **3.1.0**，网关兼容基线为 **2.3.0**，知识图谱基线为 **1.6.0**。源码版本定义不等于 Release、npm 或 GHCR 产物已经发布。
本页后续命令和业务迁移描述只适用于源码更新向导，不适用于 `deploy/`：

| 安装方式 | 更新操作（均先停止应用） |
|---|---|
| 源码 | `python update.py`，支持 core/agents/plugins/web 板块 |
| Windows/Linux Release | 安装根内 `python deploy/deploy.py update --yes`（Linux 通常用 python3）；检查用 `check`，重启用 `start` |
| npm | `npm install -g https://github.com/kesepain-KE/kemo-agent/releases/latest/download/kemo-agent-npm.tgz`，再 `kemo` |
| Docker | 同一项目目录 `docker compose stop` → `docker compose pull` → `docker compose up -d` |

部署器以主框架 `version.json.version` 管理整包，不提供 `--module` 更新语义。
`kemo check/update` 使用本机 npm 包携带的版本，不直接检查 GitHub latest。
源码向导发现 `.kemo-install.json` 会拒绝接管并提示使用原安装渠道。Release 部署更新保护用户、市场和日志文件不被覆盖，但不为它们创建数据库快照；部署包缺失全局配置时会被拒绝。
Docker 数据卷不得通过 `down -v` 删除。首装命令、安装根、故障恢复与发布产物前提见
`knowledge/global/release/deployment-and-release.md`；Release/npm/GHCR 是否已发布必须单独确认。

### 用独立新版源码升级旧安装

从 3.0.0 源码安装升级到 3.1.0 时，**不要在旧目录直接运行旧向导**。原地向导依据安装端清单生成计划，旧清单仍要求已移除的截图，也不认识 Bridge 新增的 `mobile_api.py`。仅补回截图不代表升级完整。

先停止旧安装的宿主、Bridge 和后台写入进程，另行备份用户数据与配置。在旧安装目录之外单独检出带此入口的新版源码，先从可信渠道核对提交号，确认工作树干净。使用目标安装的 Python 环境，在**新版检出根目录**运行（路径替换为自己的旧源码安装绝对路径）：

```powershell
git rev-parse HEAD
git status --short
python update.py --target-root "C:\Kemo\old-source" --dry-run
python update.py --target-root "C:\Kemo\old-source"
```

此模式仅从本地 Git 提交创建临时副本，按新版规则全量更新，不接受远程来源或分板块更新。两个目录不能相同或互相嵌套。核对目标、提交号、配置差异和覆盖清单后再确认；没有基线不等于可以覆盖。正式更新仍需构建 Web、刷新 Python 依赖并执行数据库备份与迁移。若旧向导已写入同版本号却遗漏文件，在预览和正式命令中都加 `--force`，不要手工降低版本号。首次升级或修复后确认目标 Bridge 同时包含 `mobile_api.py` 和 `mobile_api_contract.md`，再按原方式启动并核验原有设备与授权。

不要将更新器自动管理的 `.backups/update-*` 或其子目录当作目标安装。预览与正式更新都会拒绝这类路径。需要恢复时，保留原备份并在独立目录按恢复流程处理。正式更新在加锁前和锁内复核目标目录身份，即使版本和内容相同，也不能在确认后替换目录。

## 版本结构

```json
{
  "name": "kemo-agent",
  "version": "3.1.0",
  "schema_version": 1,
  "compatibility": {
    "kemo-adapter-api": "2.3.0"
  },
  "components": {
    "core": {"version": "3.1.0"},
    "agents": {"version": "3.1.0"},
    "plugins": {"version": "3.1.0"},
    "web": {"version": "3.1.0"}
  }
}
```

`version` 是全量发布版本；四个 `components.*.version` 用于单独判断板块更新。`compatibility.kemo-adapter-api` 记录当前正式验证通过的配套网关版本，不表示拒绝所有其他同协议版本。版本号使用点分数字并由更新器比较。

组件版本不要求始终与根版本相同；只修改某个板块时，可以只推进对应组件版本。更新器以 `version.json` 中的根版本和所选组件版本为准，并拒绝降级。

本次 3.1.0 为全仓源码版本定义，core、agents、plugins、web 四个组件统一推进至 3.1.0；
前端 package/lock、CLI、操作手册和当前版本文档同步更新，第三方依赖与网关协议版本不随之改号。
历史验收、旧版迁移夹具和已生成产物保留其原版本，不通过批量替换伪造新版本证据。

## 命令

```powershell
python update.py
python update.py --check
python update.py --dry-run
python update.py --module core
python update.py --module agents
python update.py --module plugins
python update.py --module web
python update.py --module all
python -m update --check
```

常用选项：

| 选项 | 说明 |
|------|------|
| `--check` | 只比较版本，不修改文件 |
| `--force` | 版本相同时仍重新安装；不能用于降级 |
| `--yes` / `-y` | 无交互执行，默认增量保留；非交互终端执行更新时必须明确添加 |
| `--dry-run` | 用正式更新的同一套规则计算计划，展示文件和脱敏配置差异，不修改安装文件 |
| `--skip-web-build` | 仅用于 `--dry-run` 预览；正式更新不允许跳过 Web 构建 |
| `--skip-deps` | 仅用于 `--dry-run` 预览；正式更新不允许跳过 Python 依赖刷新 |
| `--config-policy add-missing` | 默认策略：递归补充缺失的配置键，保留本地已有值、自定义键和整份列表 |
| `--config-policy preserve` | 配置字节不变；缺失全局配置或 schema 不兼容时阻断 |
| `--config-policy replace` | 用新版本配置替换；交互中需输入 `REPLACE`，自动化须搭配 `--yes`。旧参数 `--replace-global-config` 等价 |
| `--overwrite-modified` | 明确允许备份后覆盖或删除本地修改、缺少可信基线的受管文件；仍须确认交互计划 |
| `--allow-shorter-log-retention` | 明确授权缩短配置中的日志保留期；不授权时可用 `preserve` 保持原值 |
| `--repo-url` / `--branch` | 覆盖远程仓库和分支 |

## 全量流程

```text
读取本地/远程 version.json
  → 拒绝降级；版本一致时默认退出
  → 核对服务和写进程均已停止，校验实际克隆的版本与来源
  → 用本机已安装的板块规则计算文件、配置、构建和数据库快照计划
  → 用户确认计划及危险操作
  → 加锁复核；内容有变化时停止旧计划，交互模式重新展示并确认
  → 创建可恢复的源码备份
  → 按确认的计划写入，不再询问配置或覆盖策略
  → web：有 lockfile 时 npm ci，否则 npm install；随后 npm run build
  → core：刷新 pip 依赖
  → core：前面的源码、构建和依赖步骤成功后，再次检查写进程，备份数据库后补齐用户骨架并初始化数据库
  → 成功后提交版本和本地文件基线，释放更新锁
  → 显示备份和启动指引；默认稍后启动
```

更新计划不会导入克隆仓库里的 Python 更新模块。源码安装基线写入 `.kemo-source-update.json`；首次更新可用 Git 识别已有改动。无法判定受管文件基线时，不按干净文件覆盖。同版预览或非交互重装需要 `--force`。

更新失败按本次实际写入的路径恢复源码、全局配置、系统 Cron/内置拓展定义和 Web 构建产物。数据库迁移、用户目录补齐及依赖安装不自动撤销；回执显示失败阶段、备份位置和数据库是否可能已发生前向变更。源码恢复失败使用退出码 `3`，保留维护标记，此时先核对备份和安装树，不应启动或直接重试。

计划会单列可快照的历史、记忆、任务计划和实例结构化日志 SQLite 库。市场库与安装数据（`store/data/`）、其他用户文件、普通文本日志及消息账号映射不进入更新快照；需要恢复点时请在停机后另行备份。日志保留期按 YAML 和当前代码缺省值预览；若服务环境设置了有效的 `KEMO_LOG_RETENTION_DAYS`，其值优先。缩短配置中的保留期仍须明确授权，因为服务以后也可能在没有该环境变量的情况下运行。

只有原本直接运行 `start_web.py` 且已知原端口时，才建议显式使用结束页的启动选项。它调用现有 `restart.py` 的空闲端口模式，不终止其他进程；监听成功不等于业务验收。

### 在线写者拒绝与停机边界

源码更新器在预检、加锁复核及 core 数据库备份/骨架/迁移之前，通过既有依赖 `psutil`
只读查询操作系统活跃进程。以进程工作目录、绝对入口/参数路径及打开的本安装数据库定位，
不凭残留 PID 文件或旧状态字样认定服务在线。Python/Web 宿主、独立 cron/消息 worker、
CLI 及本安装内的自定义解释器进程均保守视为可能写者；其他安装不因目录字符串前缀相同而误判。
查询期间已经退出的进程忽略；可能写者权限不足、无法核实或缺少查询依赖则拒绝，不视为“已停止”。
提示仅含占用原因、可识别的 PID 与处理指引，不打印命令行、令牌或打开文件清单。
Windows 识别本次更新自己的虚拟环境启动器，避免误判为第二个写者；不枚举无关进程的原生文件句柄，改在目标安装内尝试以只读、独占方式打开已有 SQLite 文件及 WAL、SHM、journal 伴随文件，随后立即关闭。检查不进入 Git 元数据、依赖目录或链接目录，最多深入 32 层，超限停止。`users/node_modules` 存在用户配置时按用户目录检查，不当作依赖目录。其他平台按候选进程的打开文件检查。

Windows 探针只有在正常退出并明确报告空闲时才放行。占用时返回退出码 3，让原地升级中仍在运行的旧向导也能停止；新版向导遇到缺字段、退出码与占用状态不一致或检查失败时均拒绝继续。
占用检查放在独立检查进程，15秒有界等待，并核对PID与启动时间以防复用；
检查崩溃、超时、身份变化或回执无效均拒绝更新，不让原生异常终止更新宿主，也不按无写者放行。

检测到写者返回失败并提示“请先停止服务”，不执行自动 kill/stop，不改变消息
`processing` 状态或迁移表结构/版本戳。`--check` 与 `--dry-run` 不扫描或停止进程。
这些是活进程检查，不是阻止服务启动的跨进程租约；操作者仍须在整个更新期间保持全部写者停止，
不能把检查通过当作允许并行启动服务或任意自定义外部写者都已受控。独立 `deploy/` 渠道不由此改写。

## core — 核心与公共资源

### 完全同步目录

以下目录按远程内容同步，并删除远程已经移除的本地项：

| 目录 | 内容 |
|------|------|
| `run/` | 对话、历史、Prompt、记忆、工具与运行时核心 |
| `store/runtime/` | 能力市场源码；`store/data/` 不参与同步 |
| `provider/` | Chat/Kemo Provider、协议适配与多模态 Asset 客户端 |
| `cron/` | 定时任务执行和调度代码；`task_cron_system/` 使用合并更新 |
| `template/` | 各类创建模板 |
| `tests/` | 后端测试 |
| `knowledge/global/` | 全局知识库文档 |
| `update/` | 更新器板块实现 |

因此，本地直接修改 `knowledge/global/` 或 `template/` 会在 core 更新时被远程版本覆盖；长期自定义内容应提交到自己的分支或放入不受 core 覆盖的用户/共享数据层。

### 覆盖的根文件

`cli.py`、`events.py`、`setup.py`、`update.py`、`requirements.txt`、`requirements-dev.txt`、`config/global_soul.md`、`kemo.yaml.example`、`LICENSE`、`README.md`（兼容小写名）、`README_EN.md`、`kemo-agent.ico`、`kemo-agent.jpg`、`agents.md`、`restart.py`、`start_web.py`、`user_create.py`。

`version.json` 不由 core 提前覆盖，而是由总调度器在所选板块、迁移、依赖刷新和 Web 构建全部成功后单独提交。

### 特殊处理

- `knowledge/share/` 是用户可写的共享数据层，整个目录不参与 core 同步；源目录缺失、同名文件变化或远程删除，都不影响本机共享资料。共享文件不触发 core 的内容差异判断。
- `message/` 同步框架消息路由代码，但保留本地 `message/out/` 平台模块和运行数据。
- `cron/task_cron_system/*.json` 更新静态任务定义时保留部署机的 `next_run_at`、`latest_run_at` 和 `status`；本地独有系统任务及日志不删除。
- 全局配置按选定策略处理。增量合并保留 1.3.2 的窄范围旧默认迁移：从不高于 1.3.1 升级到不低于 1.3.2 时，若 `cron.session_idle_close_seconds` 仍精确等于旧默认值 `86400` 且目标默认值为 `5400`，则迁移到 `5400`；这项变化也会列入计划。
- 更新 `expand/global/register.py`、`sense/register.py`、`expand/share/register.py`、`skills/register.py`，不会删除这些资源根目录中的自定义模块。
- `expand/global/kemo_bridge/`、`expand/global/kemo_gateway_status/` 与 `expand/global/kemo_graph/` 是三个内置拓展。core 按清单更新运行代码、面板和说明；Bridge 的宿主工作台与独立管理台静态资源也在清单内。`module.yaml` 保留本地注入开关、健康状态和最近采集时间；本地凭据、数据库（含 SQLite 伴随文件）、运行锁、状态与面板设定不覆盖。`config/module_ui_grants.json` 由 Web 工作台管理，不随源码更新或回滚。
- 已运行 Bridge 2.1.0 的安装可原地更新，既有 peer、审计、文件授权、运行回放和设备指令保留。从 1.1.5 切换时，先停止旧桥接与宿主，将旧拓展目录移到 `expand/global/` 之外妥善备份，再安装并初始化新模块。更新器不会自动卸载旧模块或迁移旧凭据；须重新注册对端并为新工作台授权。
- core 源码同步成功后先执行 `pip install -r requirements.txt`；依赖刷新成功后才补齐现有用户骨架，并初始化缺失的记忆、历史、任务计划和运行日志数据库。这样，前端构建或依赖安装失败时不会先改用户数据库。初始化失败时自动进入恢复流程；更新器不扫描或导入其他存储格式。

## agents — 内置子智能体

- `agents/_runtime/` 完全覆盖。
- `agents/__init__.py` 覆盖。
- 远程存在的每个内置代理目录：本地不存在则新增，内容不同则完整更新。
- 本地独有的代理目录不会删除。
- `users/<name>/agents/` 完全不在此板块范围内。

内置代理如果与远程同名，会按远程版本更新；本地长期自建代理应放在用户层，避免与框架内置名称冲突。

## plugins — 可执行工具生态

插件机器契约统一为 `plugin.yaml`，方法说明保留在 `SKILL.md`，不加载旧的内嵌 JSON。
`plugins/` 根 Python 文件及图谱共用实现随版本更新；有效内置插件逐目录比较，只同步发生变化的模块。

`origin: user` 的本机插件整目录保留，即使与发布插件同名。有效元数据省略 `origin` 时按 `builtin`；
远程移除的内置插件退役时只删除框架文件，本机配置、凭据和运行数据保留。
本地独有且没有元数据的未知目录保留；元数据损坏或归属非法时在写入前失败，不猜测归属后删除。
共享技能和用户技能不属于 plugins 板块，插件归属与私有文件范围见 `knowledge/global/modules/plugin-development.md`。

## web — Web 前端与后端

`web/` 与远程同步，但保留以下依赖和构建目录：

- `web/node_modules/`
- `web/dist/`
- `web/frontend/node_modules/`
- `web/frontend/dist/`

同步范围包括 Web 应用装配、兼容服务门面、`web/routes/` 路由层、`web/services/` 领域服务层，以及 `web/schemas.py`、`web/errors.py`、`web/constants.py` 等公共契约文件。新增的分层目录会随 web 板块递归安装，不需要在部署机手动创建。

同步完成后默认在 `web/frontend/` 执行确定性安装：存在 `package-lock.json` 时使用 `npm ci`，否则使用 `npm install`，随后执行 `npm run build`。由于 Git 仓库不跟踪 `dist/`，没有 npm 时不能把旧构建产物视为更新成功；更新器会自动恢复源码并保留旧版本号。

## 版本提交规则

- 全量更新：所有步骤成功后写入远程完整版本文档，包括根版本和四个组件版本。
- 单板块更新：只推进对应 `components.<module>.version`，根版本及其他组件保持不变。
- `failed`、`partial`、用户骨架/数据库初始化失败、依赖安装失败、Web 构建失败或版本写入失败：不提交新版本号，并尝试自动恢复版本管理的源码路径。
- 使用同目录临时文件并通过原子替换写入，避免中断时留下半个 JSON 文件。

## 当前未纳入板块自动同步的路径

下列路径不在四个板块当前清单中，也不应被文档误认为会随 core 更新：

- `knowledge/share/`（用户共享资料，始终保留本机内容）
- 根目录 `.gitignore`
- `config/` 中除 `global_soul.md` 和交互处理的 `global_config.yaml` 之外的文件
- `expand/global/`、`sense/`、`expand/share/`、`skills/` 中除根 `register.py` 和三个内置拓展的受管程序/面板定义之外的模块数据
- `users/`、`tmp/`、`message/out/` 等运行数据

未受管的框架文件发生版本变化时，需要先扩展更新板块实现，或由维护者使用其他明确方式更新。
用户与共享数据不属于框架覆盖范围。不要假设 `--module all` 会覆盖未列出的路径。

## 备份规则

正式更新前在 `.backups/update-<时间>-<高精度后缀>/` 创建备份，成功完成后默认只保留最近 2 份。失败更新不会先删除旧备份。备份排除：`.git/`、虚拟环境、旧备份、`users/`、`knowledge/share/`、`runtime/`、`tmp/`、`message/out/`、Cron 运行状态、本地拓展凭据/采集数据、依赖目录和 Python 缓存。前端构建产物会纳入恢复范围，避免失败后只剩新源码配旧页面。

`users/` 与 `knowledge/share/` 不进入更新器备份；恢复旧快照时也不会写回其中的共享内容。
用户插件及插件本机配置、凭据、数据库和采集数据也不进入源码备份或回滚；
恢复内置插件程序时按当前用户归属保护目录，不覆盖后来自建或接管的用户插件。
生产使用者必须建立独立的数据备份。

## 更新前检查

1. 提交或另行备份本地代码改动和自定义插件。
2. 单独备份 `users/`、`knowledge/share/`、`kemo.yaml` 和 `message/out/`。
3. 先运行 `--check`，重大更新再运行 `--dry-run`。
4. 查看 `global_config.yaml` 差异，不盲目覆盖本地运行参数。
5. 更新后运行后端测试、前端测试和生产构建，并重启 RuntimeHost。
6. 暂存前检查 `git status --short`，排除 Cron 时间、拓展 `recent_update`、本地激活状态和采集正文。
