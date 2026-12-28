# shell

系统命令执行与进程管理工具族。支持前台同步执行、后台作业、PTY 交互、进程树取消与增量输出读取。无沙箱限制，执行前核对范围、影响和运行期限。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `exec` | 执行本地命令。`command` 必填；可选 `workdir`/`timeout_ms`/`background`/`label`/`shell_type`/`env`/`interactive`/`stdin`。前台等待命令结束；`background=true` 返回稳定 `process_id`。 |
| `process_read` | 增量读取后台进程/PTY 输出。`process_id` 必填；`cursor` 来自上次 `next_cursor`，`wait=true` 等待新输出或终态，`timeout_ms` 仅约束本次等待。 |
| `process_write` | 向 PTY 写入按键文本；`process_id`+`chars` 必填，`chars` 原样发送、不自动回车（提交一行以 `\r` 结尾）。可传上次回执的 `sequence`。 |
| `process_status` | 查询后台进程状态；`wait=true` 等待终态；返回 `status`、`terminal`、`exit_code`、`timed_out`、`cancelled` 等。 |
| `process_cancel` | 取消后台进程及其进程树。 |
| `process_resize` | 调整 PTY 终端尺寸（`cols=10..400`、`rows=2..150`）。 |

## 使用原则

1. **专用工具优先**：文件读写用 `read_file`/`write_file`/`apply_patch`，网页/HTTP 用 `http_request`/`read_url`；`exec` 仅用于系统命令或没有专用工具的场景。
2. **不可逆操作先确认**：执行删除、覆盖、格式化、批量修改前先列目录核对目标范围，向用户展示影响并取得确认。
3. **先看退出码和输出**：非零退出是命令失败，不表示执行器故障；退出码为 0 也要核对真实结果。同一命令连续失败 2 次停止盲重试并报告。
4. **合理设置超时**：`timeout_ms` 为毫秒；前台最多 3600000，后台最多 86400000。省略时使用 `tools.timeout` 默认值并受一小时上限约束。非零退出或超时会返回结构化执行状态；超时未退出时先查进程状态再决定是否重试。
5. **默认前台**：任务需要命令结果才能继续时使用 `background=false`；只有适合脱离当前步骤的工作才用后台，不要用 `wait_for_condition` 等待已由 `process_*` 跟踪的作业。
6. **匹配当前平台**：未指定 `shell_type` 时自动选择；只有命令确实依赖某种语法或登录配置时才显式指定解释器。Windows 下文件分段读取优先用 `read_file`，不要直接用 Unix 专属 `head`。

## 交互与后台

- PTY：`exec` 传 `background=true, interactive=true, command="python -i"`；启动后先 `process_read` 看提示，再 `process_write` 输入。普通后台作业不能中途切换 PTY。
- `process_read` 的 `cursor` 必须来自上次 `next_cursor`；`output_truncated=true` 表示旧片段已丢失。终端重绘可能重复文字，不是完整屏幕快照。
- `process_write`/`process_resize` 的 `sequence` 来自最近回执；回执丢失先核对，不换序号盲目重发。
- 后台作业按用户、来源和对话空间隔离；`exec` 返回的 `process_id` 用于后续所有 `process_*` 调用，不要重新 `exec` 同一命令。
- 作业终态与输出通过 `process_status`/`process_read` 获取；取消使用 `process_cancel`。退出码 0 不代表业务验收通过。

## 结果字段

- 通用：`ok`、`operation`、`process_id`、`status`、`terminal`、`exit_code`、`signal`、`timed_out`、`cancelled`、`truncated`、`next_cursor`、`effective_timeout`/`effective_timeout_ms`。
- 前台 `exec`：`output`、`shell_type`、`exit_code`、`timed_out`、`truncated`、`terminal=true`。
- 后台 `exec`：返回 `process_id`、`status=starting/running`、`terminal=false`；启动失败时返回明确错误。
- 查询：`wait_outcome`（`output`/`finished`/`timeout`）、`output`、`next_cursor`、`job_succeeded`（旧兼容字段可能同时出现）。
