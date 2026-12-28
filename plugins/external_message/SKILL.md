# external_message

外部消息工具族：替用户向已绑定的平台发送文本或文件。先核实收件人、内容和授权。仅拟稿时不发送，送达未确认时不自动重发。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `send_message` | `platform`、`target`、`chat_type`（private/group）、`message` 必填；向目标发送非空文本。 |
| `send_file` | `platform`、`target`、`chat_type`、`file_path` 必填；只发送当前用户 `download/`、`file_upload/` 或项目 `tmp/` 内普通文件，使用绝对路径；拒绝其他路径及含符号链接/目录联接的父路径。 |

## 发送原则

- 发送前确认平台已在 `message/out/` 配置、绑定当前用户并处于运行状态；不要向未验证目标发送。
- 只有显式成功回执才返回 `ok=true` 与 `delivery_status=confirmed`；未确认或发送异常返回 `delivery_status=unconfirmed`、`send_unconfirmed`/`retryable=false`，表示可能已送达，必须先核对目标会话，不能自动重复发送。
- 结果包含 `message_id`、`platform`、`target`、`chat_type`（文件发送含 `file`），不把受理说成已送达。
- 消息内容与文件路径不得泄露凭据；发送及回复须有明确成功回执。

## 创建外部消息平台模块：四步流程

1. **判断是否需要新平台**：先检查 `message/out/`；已有平台换账号改现有配置；临时发送用本工具。只有全新平台或现有模块无法满足时才新建。
2. **确认基本信息**：目录名匹配 `^[A-Za-z][A-Za-z0-9_-]{0,63}$`；显示名称、绑定用户、能力声明和工具白名单；能力至少包含 `receive_text` 与 `send_text`；`machine_id` 唯一。
3. **确认框架合同和实现方式**：读取 `template/message/` 与消息入口合同；模板只是参考，按真实 SDK 与复杂度选择极小实现/内部模块/完整工程，并确认声明入口如何适配。
4. **检查冲突并创建**：确认 `message/out/<platform>/` 不存在，汇总配置并获用户最终确认后，用正常文件或代码工具建立最小合同并完善实现。`create_platform` 是流程，不属于本工具动作。

## 安全约束

- 平台目录不得越出 `message/out/`，不得包含符号链接或目录联接；`schema_version=1`，`machine_id` 与 `platform` 唯一，`bound_user` 必须是已有用户。
- 自由实现不能绕过声明路径、生命周期、队列、附件、权限和停止合同；入口及其导入代码运行在框架进程信任边界内，只能使用可信代码。

## 结果字段

`ok`、`operation`、`message_id`、`platform`、`target`、`chat_type`、`delivery_status`（confirmed/unconfirmed）、`file`（send_file）；失败返回 `error`（`code`/`category`/`message`/`repair_action`）。
