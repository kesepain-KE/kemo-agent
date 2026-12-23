# 一键部署、日常运维与发布

## 范围与发布状态

本文是 `deploy/` 独立部署系统的知识合同；源码业务更新器另见 `knowledge/global/release/version-and-update-modules.md`。
当前源码定档版本为 **3.1.0**，配套 `kemo-adapter-api 2.3.0`，并与 `kemo-graph 1.6.0` 使用已核对的 Kemo 2.0 协议。
版本唯一真值是根目录 `version.json.version`。Windows、Linux、npm、Docker 不另设部署版本。

**安装入口实现不等于线上已发布。** 原生远程安装须先推送安装脚本，并上传对应 Release 资产；
npm 与 Docker 须分别发布分发包和镜像。Git push 不会自动完成这些发布。
旧版的本地验收包不能重命名为 3.1.0；必须按新版本重新构建和打包。
已完成的验收范围与未完成的远程/容器验收见 `deploy/VALIDATION.md`，不要声称全部渠道已经上线。

## 选择渠道与安装根

| 渠道 | 宿主依赖 | 默认安装根 | 日常入口 |
|---|---|---|---|
| Windows | Python 3.10+ | `%USERPROFILE%\.kemo-agent` | 安装根中的 `deploy/deploy.py` |
| Linux | Python 3.10+、可用的 venv/ensurepip | `~/.kemo-agent` | 安装根中的 `deploy/deploy.py` |
| npm | Node.js 18+、npm、Python 3.10+、可用的 Python 虚拟环境 | 用户主目录下 `.kemo-agent` | `kemo` |
| Docker | Docker Engine、Docker Compose | 容器 `/data` 命名卷 | 同一项目的 `docker compose` |
| 源码 | Git、Python 3.10+、Node.js/npm（前端构建） | 克隆的源码目录 | `setup.py` / `start_web.py` / `update.py` |

Release 包含预构建前端；原生安装不要求 Git/Node.js，但仍需安装应用的 Python 依赖，
只有部署器本身零第三方依赖。macOS 可复用 Unix 入口，尚未完成目标系统实机验收。

网页文件空间的 Office 预览使用可选的 LibreOffice 本机转换。需要预览 Word、Excel、
PowerPoint/ODF/RTF 时，在运行后端的主机或容器内安装 LibreOffice（PATH 中有
`soffice`/`libreoffice`，Windows 也识别默认安装路径）。缺少此依赖时其他文件预览与原文下载
照常使用，Office 显示安装提示；不自动上传到云预览服务。

同一安装根不能在渠道间接管，也不能交替使用旧 `update.py` 和独立部署器更新。
非空未受管目录不会被接管，开发仓库不能作为首装目标。首装时通过 `--install-root`
指定独立路径；npm 使用 `KEMO_INSTALL_ROOT`。本版不提供安装目录迁移。
使用安装树内的部署入口会自动识别该树的渠道和根目录。

### 旧源码更新器的数据库恢复边界

`update.py` 的 core 更新在源码、前端和依赖处理成功后、初始化任一用户库之前，
使用 SQLite backup API 完整备份已有的用户 history/memory/tasks 及实例 logs。
备份集位于 `runtime/db_backups/update-<UTC时间>-<唯一标识>/`，全部完成后才写
`manifest.json` 的 `complete` 标记；任一备份失败即停止，不开始数据库初始化。
初始化函数独立调用也保留此前置保护；dry-run 不创建备份。

每个库自身的迁移还会检查 schema 版本并在需要时保存迁移前快照。超前版本拒绝修改，
迁移失败回滚该库事务；**源码自动回滚不表示已迁移的其他数据库自动回滚**。
CardStream schema 7 → 8 为历史标签新增表和索引，旧版程序拒绝打开已升级的历史库。
迁移成功后如果已有新写入，不能直接用迁移前备份覆盖；先停止全部写进程并保全升级后的数据库。
备份位置、逐库恢复示例、WAL 和停止全部写进程的要求，见
`knowledge/global/runtime/storage-and-persistence.md` 的“SQLite 初始化、迁移与恢复安全”。
备份不自动清理；跨库备份并非全局原子快照。以上不改变独立 deploy 安装渠道，
不得因此混用两个更新入口或宣称 deploy 数据库已支持自动逆迁移。

## 四渠道首装命令

以下远程命令仅在各自发布产物就绪后使用。引导脚本固定到提交并验证 SHA-256；校验失败不要继续。

### Windows / PowerShell

```powershell
$file = New-TemporaryFile
Invoke-WebRequest 'https://raw.githubusercontent.com/kesepain-KE/kemo-agent/19a24261f3faedeead1b4a39082c1244289b1c79/deploy/bootstrap.py' -OutFile $file.FullName
if ((Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash -ne 'a31851ae3693dab3df99d234a247529e58012f5aa5e3a00ac53c3cde92631c2d') { throw 'Bootstrap SHA256 mismatch' }
python $file.FullName --platform windows --version 3.1.0
if ($LASTEXITCODE) { throw 'Install failed' }
python "$env:USERPROFILE\.kemo-agent\deploy\deploy.py" start
```

仅有 `py` 启动器时，将命令中的 `python` 换成 `py -3`。安装脚本支持下载后使用
`-Version`、`-InstallRoot`、`-Yes` 参数；不会自动安装系统 Python、修改 PATH、提权或创建系统服务。

### Linux

```sh
file=$(mktemp) && curl -fsSL 'https://raw.githubusercontent.com/kesepain-KE/kemo-agent/19a24261f3faedeead1b4a39082c1244289b1c79/deploy/bootstrap.py' -o "$file" &&
python3 -c 'import hashlib, pathlib, sys; sys.exit(0 if hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest() == "a31851ae3693dab3df99d234a247529e58012f5aa5e3a00ac53c3cde92631c2d" else "Bootstrap SHA256 mismatch")' "$file" &&
python3 "$file" --platform linux --version 3.1.0 --yes
python3 "$HOME/.kemo-agent/deploy/deploy.py" start
```

Linux 引导示例使用非交互安装确认；`start` 默认仍走首次配置向导。Windows/Linux 安装脚本
只安装，不自动常驻启动。首次 `start` 调用 `setup.py --skip-deps --skip-web` 初始化配置与用户，
之后启动 `start_web.py`；`init` 只初始化。首次 `start --yes` 仍需显式指定
`--yes --profile companion` 或 `--yes --profile work`，不再存在隐式默认记忆模式。
默认 Web 地址为 `http://127.0.0.1:1357`，首次使用仍应完成模型服务及访问凭据配置。

### npm

```sh
npm install -g https://github.com/kesepain-KE/kemo-agent/releases/latest/download/kemo-agent-npm.tgz
kemo
```

包内附带该版本的应用 ZIP。无 `postinstall`，首次 `kemo` 才部署并启动。
`kemo check` / `kemo update` 的目标是本机 npm 包附带的版本，不是 GitHub 最新 Release。

### Docker

在一个专用且后续固定的 Compose 项目目录中执行，不要覆盖已有 Compose 文件：

```sh
curl -fsSL https://raw.githubusercontent.com/kesepain-KE/kemo-agent/main/deploy/docker/docker-compose.yml -o docker-compose.yml && docker compose up -d
```

默认镜像 `ghcr.io/kesepain-ke/kemo-agent:latest` 必须先发布；也可通过 `KEMO_VERSION`
指定已发布的主框架版本标签。数据挂载到 `/data`，每次新镜像启动都会判断版本并事务同步
受管应用文件，而不只是初始化空卷。依赖预装在镜像中，启动时不联网安装。
默认宿主只绑定 `127.0.0.1:${KEMO_WEB_PORT:-1357}`，容器内固定 1357。
容器采用 UID/GID 1000，使用 bind mount 时须预先准备目录权限。

## 日常启动、检查、更新和恢复

原生安装关闭启动进程后不会自动常驻或开机自启。更新前先停止应用，尤其是绕过部署器
直接启动的进程；`--yes` 不代表可以安全地在线覆盖运行中的代码。

Windows 默认路径：

```powershell
python "$env:USERPROFILE\.kemo-agent\deploy\deploy.py" start
python "$env:USERPROFILE\.kemo-agent\deploy\deploy.py" check
# 先停止应用；check 只检查，不会升级
python "$env:USERPROFILE\.kemo-agent\deploy\deploy.py" update --yes
python "$env:USERPROFILE\.kemo-agent\deploy\deploy.py" start
# 仅在存在未完成的部署事务、需要恢复时使用
python "$env:USERPROFILE\.kemo-agent\deploy\deploy.py" recover
```

Linux 默认路径：

```sh
python3 "$HOME/.kemo-agent/deploy/deploy.py" start
python3 "$HOME/.kemo-agent/deploy/deploy.py" check
# 先停止应用
python3 "$HOME/.kemo-agent/deploy/deploy.py" update --yes
python3 "$HOME/.kemo-agent/deploy/deploy.py" start
# 中断事务恢复
python3 "$HOME/.kemo-agent/deploy/deploy.py" recover
```

npm 先停止应用，升级分发包，再启动：

```sh
npm install -g https://github.com/kesepain-KE/kemo-agent/releases/latest/download/kemo-agent-npm.tgz
kemo
```

Docker 始终在同一 Compose 项目目录执行：

```sh
docker compose logs -f
docker compose stop
docker compose pull
docker compose up -d
```

保持相同项目目录、项目名和数据卷；**不要用 `docker compose down -v` 更新**。
如果换项目后看到空白数据，先排查是否选择了新卷，不要删除原卷。

## 数据与故障边界

- 部署更新以整份 Release 为单位，不接受旧更新器 `--module core/agents/plugins/web` 的语义。
- `check` 只检查，`--dry-run` 只生成计划，`--files-only` 不准备运行依赖，均不能报告成部署成功。
- 用户数据、凭据、绑定、运行配置及数据库受保护；配置按键路径保留旧值、添加新键，类型或 schema 冲突拒绝更新。1.3.2 仅对一个已知旧默认执行迁移：从不高于 1.3.1 的安装升级时，若 `cron.session_idle_close_seconds` 仍精确等于 `86400` 且新包默认值为 `5400`，部署器将其改为 `5400`；其他自定义值不变。
- `knowledge/share/` 是用户共享资料，发布打包排除整个目录；部署更新不覆盖、不删除其中的文件，并解除旧安装清单对共享文档的管理。`--overwrite-modified` 也不覆盖受保护共享资料。源码备份与回滚同样跳过此目录，应另行备份。
- 未知文件冲突不静默覆盖；受管代码有本地改动时需显式授权覆盖。`--force` 只允许同版重装，不自动允许降级或覆盖改动。
- 新依赖环境准备完后切换，更新有持久化事务和失败回滚；进程被强杀留下未完成事务时用 `recover`。
- 保留两次成功备份，但不提供数据库逆向迁移，不能把代码降级当作完整数据恢复。重要数据仍应另行备份。
- 不声称 deploy 与旧业务更新器的全部迁移语义等价。安装版本与部署记录漂移时先排查混用入口。

## 维护者打包与发布

### 授权与用户指定的推送工作流

只有用户明确授权对应操作时才提交、推送、打 tag、发布或覆盖部署；代码修改、本地验收通过、
版本定档与正式渠道发布不是同一动作。“不推送”“不上传云端”不表示删除任何本地文件。
修改版本前先执行 `.github/scripts/check_versions.py`，再核对全部版本面；没有升级授权时保持原版本。

用户显式采用 `user_create/push-workflow` 工作流时，按其最新正文和既有指定顺序执行：
版本号提交 → 完成源码、构建、打包预检与隔离安装验收 → 更新本地 obsidian 知识图谱（开发临时目录，不推送）
→ 推送 main → 打 tag 并等待 CI/Security 全绿 → 创建 Release → 最后更新 kemo-agent-doc。
这是一条特定用户工作流，不是源码修复默认获得的外部操作授权；用户已修改顺序时遵循其新指令。
各项更新采用独特中文叙事说明，不含表情包，不复制一次说明充当全部变更。

本地完整检查每阶段超时至少设置 3600 秒，任何未解决失败均停止发布流程并报告原因；
原始失败与复验证据分别保存，不改写失败报告伪造一次全绿。本地绿灯也不能替代发布后的远程产物核验。

标准资产（非 GitHub 自动源码 ZIP）：

```text
kemo-agent-release-<version>.zip
kemo-agent-release-<version>.zip.sha256
```

ZIP 顶层是 `release-manifest.json` 和 `tree/`，包含主框架、部署器与预构建前端。
包名、manifest、`tree/version.json` 和默认 `v<version>` Release 标签须一致。
官方 Release digest 或官方 `.sha256` 用于校验；镜像仅回退 ZIP 下载，不提供可信校验值。

知识分类功能已退役，新的发布包不再携带 `classify.sqlite3` 或 `classify.sql`。
本机既有分类数据库继续由运行期数据保护策略保留，升级不会为清理旧功能而删除数据。
共享知识层仅分发空的 `knowledge/share/.gitkeep`，用于缺失时创建目录，已有共享资料完全保留；
旧分类数据库不再作为发布种子接受。插件统一分发 `plugin.yaml` 与 `SKILL.md`，
打包器排除 `origin: user` 的整个目录及内置插件的私有配置、凭据、运行数据。
独立部署按当前归属跳过用户插件的覆盖和删除，并解除这些文件的受管记录；
插件元数据读取失败时明确中止，不降级成可覆盖的内置插件。

先构建前端，再从仓库根运行：

```sh
npm --prefix web/frontend ci
npm --prefix web/frontend run build
python -B deploy/pack.py --out deploy/artifacts/release-ready
```

输出位于 `deploy/artifacts/release-ready/<version>/`，包含 ZIP、校验文件、`npm/` 发布暂存目录和
`docker/` 构建上下文。输出已存在时换一个新的 `--out`，工具拒绝覆盖。
默认只纳入 Git 已跟踪交付文件，额外纳入前端 dist；正式发布须从审核过的提交工作树打包。
`--include-untracked` 仅供开发验收，不应不经审核用于正式发布。

发布者需要分别上传 ZIP 和校验文件到对应 Release、发布生成的 npm 暂存目录，以及构建并推送
Docker 主框架版本标签（需要默认入口时同时发布 latest）。不要直接发布标记 private 的
`deploy/npm/` 源码目录。`pack.py` 不提交、不推送、不发布，现有 CI 也不能被假定自动完成此链路。
具体操作和完整参数见 `deploy/README.md`。

## 测试分层与发布门禁

可提交、随源码上传的正式部署测试位于 `tests/deploy/`，由常规发布红线自动收集：

```powershell
python -m pytest tests/deploy -q
```

`deploy/tests/` 仅保留兼容薄入口，导入同一份正式断言，不允许再维护一套平行测试：

```powershell
python -B -m unittest discover -s deploy/tests -v
```

### 当前发布检查入口

仅 `main` 或可在 `origin/main` 历史中核实的当前版本标签可正式打包。`kemo-preview`、`dots` 等分支可以与正式版本同号；区分产物时核对 `build-manifest.json` 中的 `release_channel`、`git_branch`、`git_commit` 和 `base_commit`。不要根据版本号推断发布状态。

在仓库根目录运行以下检查。任何一步失败都要停下，不能沿用旧构建。

```powershell
python -B .github/scripts/check_versions.py
python -B .github/scripts/check_repository_hygiene.py
python -B .github/scripts/check_agents_manual.py
python -m pytest -q tests --ignore=tests/template_tests --ignore=tests/contracts/kemo_v1 --ignore=tests/contracts/kemo_v2
python -m pytest -q tests/contracts/kemo_v2
python -m pytest -q tests/template_tests
npx --yes pyright@1.1.414
python -m compileall -q run provider plugins
git diff --check
npm --prefix web/frontend ci
npm --prefix web/frontend test
npm --prefix web/frontend run build
python -B deploy/pack.py --check-release
```

CI 另将用户停止与进程树清理、同批重复调用稳定性分别检查。打包预检核对主站及四个模块的构建指纹，不写发布包。开发工作树包含未跟踪文件时只做本地 `--check-release --include-untracked`。正式渠道在干净检出上另执行 `python -B deploy/pack.py --check-release --official`。完整流程以 `.github/workflows/ci.yml` 和 `deploy/README.md` 为准。

浏览器交互、隔离安装、更新后的数据保留、Docker 旧卷、远端下载与真实厂商联调分别验收。本地预检通过不表示已经部署、推送或发布。
