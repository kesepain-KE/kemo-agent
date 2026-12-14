# S0 · 基线

交接包 SHA256 `fa9b8af8cc71a1061307de116b22146c16b2ca1d29a12d3db8282789ddf59ea8`，清单 13 项全部校验。阅读 ZIP 14 项，包括验收目录和模板。

| 仓库 | main / kemo-preview 基线（各仓两分支一致） | 实施分支 | PR 目标 |
|---|---|---|---|
| kemo-agent | 16cb94fc4fd2163798c52123b83d9bba9444ed0b | dots | kemo-preview |
| kemo-adapter-api | fa5e49aeb2b5252f349ed18b0053a07ac1733318 | dots | kemo-preview |

协议 2.0，Gateway vendor SHA256 `11f5eb0b3dfc37c66a7d327859b00e94a24dc1edc79cc7c223275a2f34262b54`。Gateway 实际基线 v2.2.0（不是交接建议的 2.1.0）。

- Agent 主循环：`run/conversation/main_orchestration.py` accepted response → `runtime_helpers.response_payloads` → RAW/VIEW / 内部执行 ledger → `run/cards/assembly.py:protocol_items` → `run/cards/barrier.py` 实际请求计量；直连 `provider/adapters/chat_bridge.py` → `provider/adapters/compat.py` → Chat HTTP；网关 `provider/kemo_gateway.py` / Kemo v2。
- 子代理使用 `run/agents/card_stream.py` 的独立内存续接，恢复时清理；Cron 普通任务走 `run/tasks/scheduler.py`，维护任务走 AgentRunner。未确认生产实际路由。
- Agent `provider/adapters/compat.py:165–178,1053–1067,1308–1316` 在入 CardStream 之前重映射部分 ID，`run/cards/assembly.py:22–27,58–75,88–124` 再哈希并仅投影同模型 opaque 状态；可读原生推理未回传。动态 user tail 在稳定历史之后，但旧 tail 会消失（`assembly.py:130–177`）。
- Gateway DeepSeek preset 使用 generic OpenAI Chat adapter。`gateway/adapters/builtin/common.py:18–28,75–160` ID 归一化、普通推理未编码且拒绝 opaque；`openai_chat.py:115–144,206–266` 正文 + 未知 finish_reason 仍可判 completed。推理-only 修复已在基线。
- Gateway `gateway/tracing.py:72–110` 記原始交换，现有测试覆盖 raw SSE；不得盲开启原生回放外泄。SQLite v8 RAW CHECK 不允许 reasoning kind；新增 kind 需要迁移，不能修改旧 RAW。
- Agent CI: ci.yml / security.yml；网关 version-update.yml / web-restart.yml。未删改现有门禁。

## 已执行的红灯与兼容检查

- 网关源码提取真实 `OpenAIChat.result` 的离线测试：未知终态 + 正文返回 completed，exit 1。
- Agent 真入口 `iter_request_events` 到断网 mock：缺原始身份/推理时假上游提前 final，独立验收只发现 A，没有 B，实际 2 请求而不是 3，exit 1。
- 对基线重建 Agent 协议 artifact：ZIP SHA `3a19fd30dcb021ee42ba34849b03e0e60e91fe291870cf1263b08694e0ff10cb` 不同于 Gateway vendor，schema 和 fixtures 摘要相同；有若干运行时 Python 实现差异，不能依据 schema 一致宣称二者 artifact 字节一致。此次使用兼容扩展而不更换锁。
- 基线 Agent 合同 55 项通过、1 个既有警告。新增四种结构化记录在棕地 Agent/Gateway artifact 之间往返一致；不等于原生 wire 层已通过。
