# network

HTTP 网络请求与网页正文读取工具族。无网络范围限制，只访问获准目标；发送前核对私人信息的披露范围。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `http_request` | 发送 HTTP 请求。`method`（`GET`/`POST`/`PUT`/`PATCH`/`DELETE`）与 `url` 必填；可选 `headers`/`body`/`timeout_ms`/`max_bytes`。`GET`/`DELETE` 不接受 `body`。 |
| `read_url` | 提取网页正文。`url` 必填；可选 `format`（`text`/`markdown`）、`strategy`（`auto`/`direct`/`reader`）、`reader_service`（`auto`/`jina`/`markdown_new`/`defuddle`）、`timeout_ms`/`max_chars`。 |

## 使用原则

1. **选对工具**：查 API 或获取原始响应使用 `http_request`；阅读文章、提取网页正文使用 `read_url`。
2. **选择 read 策略**：一般网页使用默认 `auto`（先本地解析，失败或正文为空时回退 reader）；只允许本地解析时用 `direct`；明确使用第三方服务时用 `reader`。
3. **reader 私密 URL 边界**：`reader_service=auto` 只转发不含凭据、查询参数或片段的公网 URL，并在同一超时预算内按 `jina → markdown_new → defuddle` 尝试。私有链接、本机地址或带凭据 URL 必须用 `direct`，自动 reader 会拒绝转发。
4. **控制超时与大小**：`timeout_ms` 未提供时使用 `tools.timeout`；`max_bytes` 默认 2MB、上限 10MB（`http_request`）；`max_chars` 默认 20000、上限 100000（`read_url`）。响应超过统一结果预算时由框架处理。
5. **处理错误**：失败时读取 `error` 字段（含 `code`/`message`/`retryable`/`repair_action`），不盲目重复请求；HTTP 错误保留 `status`/`status_code`。

## 结果字段

- `http_request`：`ok`、`operation`、`method`、`status`、`headers`、`body`（JSON 自动解析）、`url`、`final_url`、`content_type`、`truncated`；失败时 `error`。
- `read_url`：`ok`、`operation`、`url`、`final_url`、`text`、`markdown`（`format=markdown` 时）、`chars`、`source`（`direct` 或 `reader:<service>`）、`content_type`、`truncated`、`format`；失败时 `error`。
