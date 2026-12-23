# 安全问题报告 / Security reporting

如果问题可能暴露数据、绕过保护、破坏恢复能力或影响发布完整性，请不要把细节贴到公开 Issue、PR 或讨论区。

1. 在本仓库的 **Security → Advisories** 查看是否提供 **Report a vulnerability**。仅在该入口可用时提交私密报告。
2. 如果入口不可用，请通过[维护者公开资料](https://github.com/kesepain-KE)中列出的私密联系方式询问安全接收渠道。若没有可用渠道，只在 Issue 中请求建立私密联系，不附细节。
3. 在私密渠道提供受影响的版本或提交、系统与安装渠道、影响范围、使用虚构数据的最小复现及已知缓解方法。说明是否已在独立副本上验证。
4. 不要附密钥、访问令牌、真实会话、用户目录、完整数据库、控制水位文件或未脱敏日志。若凭据已公开，先撤销或轮换。

请保留原始现场，使用隔离副本验证修复。源码修复合入、发布资产可用与已有安装完成升级是三个不同状态。

## English

Please do not disclose sensitive issues in public issues, pull requests or discussions.
Use **Security → Advisories → Report a vulnerability** if that option is enabled.
Otherwise request a private channel using the [maintainer profile](https://github.com/kesepain-KE).
If none is listed, open a public request for private contact **without details**.

Privately include the version or commit, platform, installation channel, impact, a minimal reproduction
with synthetic data and any known mitigation. Never send real credentials, user archives, memory
control files or unredacted logs. Revoke exposed credentials and verify changes on isolated copies.
A source fix is not a published release or an upgrade of an existing installation.
