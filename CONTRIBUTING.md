# 参与贡献 / Contributing

普通缺陷请提供版本或提交、平台、安装方式、预期结果与最小复现。隐私或安全问题请先读 [SECURITY.md](SECURITY.md)。

## 本地验证

1. 从目标分支创建独立工作分支，确认基线提交。不要在正在运行的安装目录中开发。
2. 在隔离的 Python 环境安装 `python -m pip install -r requirements-dev.txt`。涉及 Web 时在
   `web/frontend` 运行 `npm ci`。使用仓库的 npm 锁文件，不混用其他包管理器。
3. 在仓库根目录执行：

```sh
python -m tests.validation quick --dry-run
python -m tests.validation quick
python -m tests.validation standard --base origin/main
git diff --check
```

比较其他分支时替换基线。快速验证只是反馈；共享基础设施、持久化、发布变动或范围不确定时执行
`python -m tests.validation full`。验证选择器、独立合同及平台差异见 [测试说明](tests/README.md)。
前端改动需要在 `web/frontend` 执行 `npm test` 和 `npm run build`；构建会检查 ESLint、
旧 JS 类型、TypeScript、产物大小与路由。前端使用真实服务时还要核对浏览器实际加载的产物。

## 提交前检查

- 一次解决一个明确问题。行为改动附回归测试，优先使用临时用户、模拟 Provider 和临时数据库。
- 不提交真实用户配置、数据库、密钥、运行日志、工作缓存或未脱敏截图。不为通过门禁而降低阈值或缩短长程测试。
- 变更数据库时说明旧库读取、备份、失败回滚与新旧写端边界。涉及发布依赖时同步核验锁、许可证与构建快照，见 [部署说明](deploy/README.md)。
- PR 说明动机、受影响路径、命令与验证结果、未验证平台和回滚方式。发布、标签和部署由维护者单独决定。

## English

Branch from the intended base. Use an isolated Python environment, install `requirements-dev.txt`,
and run the checks above from the repository root. Replace the comparison ref when appropriate.
For Web changes run `npm ci`, `npm test` and `npm run build` in `web/frontend`. Use
`python -m tests.validation full` for shared infrastructure, storage or release changes.
Use synthetic data and include regression tests, verification output, untested platforms and rollback
notes. Do not submit private data or credentials. Report sensitive issues via [SECURITY.md](SECURITY.md).
