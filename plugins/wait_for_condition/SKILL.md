# wait_for_condition

在最长两小时内等待明确条件。适合等待外部进程退出、文件状态变化或服务端口就绪；条件满足会立即返回，不固定等待到上限。普通工具调用由框架等待结果；受管理后台任务由框架跟踪，不要用固定时长空转。

## 使用原则

1. **框架后台作业由框架跟踪**：必要的 `exec(background=true)` 和子代理任务会由框架跟踪并在结束后交付结果。只有确实需要独立检查既有作业时才使用 `job_exit`；不要以等待工具代替任务进度。
2. **必须显式给出上限**：`timeout` 为最长等待秒数，范围 1～7200。不要无依据地直接使用两小时，应按任务规模选择合理期限。
3. **外部进程需要可靠身份**：无法使用受管理作业、但确实取得外部进程 PID 时使用 `process_exit`。优先同时提供 `process_started_at`；`process_name` 只能作为较弱的辅助核验。任务会写完成文件时使用 `path_exists`，服务启动时使用 `tcp_open`。不要用固定时长代替可验证条件。
4. **可提前唤醒**：条件在首次检查或轮询中满足便立即返回。`check_interval` 默认 5 秒，范围 0.1～60 秒。
5. **超时不是工具故障**：等待到上限仍未满足条件时返回 `status=timeout`。智能体应检查目标状态后决定继续等待、诊断或取消，不能宣称任务已经失败或完成。
6. **支持紧急停止**：框架取消信号会中断等待。不要通过无人管理的线程或子进程绕过取消机制。
7. **进程重启边界**：等待调用本身不会在 kemo-agent 重启后自动恢复；Shell 受管理后台作业记录仍可用 `process_status` 查询并继续按 `job_id` 等待。后台作业返回的日志路径以项目根目录为基准，使用 `read_file` 工具读取时先拼接项目根目录。

## 条件

| condition | 必要参数 | 提前返回条件 |
|---|---|---|
| `job_exit` | `job_id` | 受管理后台作业进入 completed / failed / cancelled / interrupted |
| `process_exit` | `pid`；建议附 `process_started_at` | PID 对应进程不存在，或 PID 已由另一个进程复用 |
| `path_exists` | `path` | 文件或目录出现 |
| `path_missing` | `path` | 文件或目录消失 |
| `path_changed` | `path` | 存在状态、类型、大小或修改时间相对调用开始发生变化 |
| `tcp_open` | `host`、`port` | TCP 连接成功 |
| `tcp_closed` | `host`、`port` | TCP 连接失败 |

Schema 按 `condition` 分支声明条件必填：`job_exit` 需 `job_id`，`process_exit` 需 `pid`，`path_*` 需 `path`，`tcp_*` 需 `host` 与 `port`。相对 `path` 按 kemo-agent 项目根目录解析；外部程序在其他工作目录写文件时必须传绝对路径。返回的 observation 会同时给出请求路径、解析后路径和解析基准。`path_changed` 不计算完整文件哈希，以免轮询大型文件时造成额外负担。

`process_exit` 的诊断结果：首次检查目标就不存在时返回 `trigger=process_already_absent` 和 `ever_observed_alive=false`；已观察到存活后退出返回 `trigger=process_exit`；PID 存在但创建时间或名称不匹配时返回 `trigger=process_replaced`。若系统拒绝身份查询，`identity_match=null`，工具只按 PID 存在性兼容等待，不会谎称身份核验成功。

## 返回状态

- `triggered`：明确条件满足；查看 `matched=true`、`observed`、`elapsed`、`trigger` 和 `observation`。
- `timeout`：达到最长等待时间，但目标条件尚未满足；`matched=false`、`timeout=true`，这是正常结果而非工具失败。
- `cancelled`：插件直接观察到取消信号。主运行时也可能把用户紧急停止统一呈现为工具取消事件。

结果统一包含 `operation`、`matched`、`observed`、`elapsed`、`timeout`，并保留 `status`/`elapsed_seconds`/`observation`。

## 示例

需要独立检查一个已存在的 Shell 受管理后台作业时：

```json
{"condition":"job_exit","job_id":"job_0123456789abcdef0123456789abcdef","timeout":7200,"check_interval":5}
```

等待外部进程退出（PID 与创建时间应来自可靠观测）：

```json
{"condition":"process_exit","pid":12345,"process_started_at":"134321965988268845","timeout":7200,"check_interval":5}
```

等待结果文件出现：

```json
{"condition":"path_exists","path":"tmp/jobs/result.json","timeout":1800,"check_interval":3}
```

等待本地服务启动：

```json
{"condition":"tcp_open","host":"127.0.0.1","port":8000,"timeout":600,"check_interval":2}
```
