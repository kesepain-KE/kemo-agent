# history_search

历史归档检索工具族。默认只读正文；仅锚点读取可显式开启工具卡预览，不含思考。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `history_search` | 按关键词/全文检索历史归档；支持 `limit`/`since`/`until`/`role`/`match_mode`/`regex`/`max_snippet`/`context_messages`/`offset`/`page_char_limit`/`source`/`session_id`。返回 `matches`、`total`、`next_cursor`、`truncated`。 |
| `history_list` | `mode=list` 列出归档，`mode=dates` 查看日期目录；支持 `date`/`since`/`until`/`limit`/`offset`/`source`/`session_id`。 |
| `history_read` | `archive_id`+`cursor` 分页续读，或 `anchor_card_id` 预览前后正文；锚点读取可选 `include_tools=true` 与 `max_tool_chars`。 |

## 使用原则

1. **检索与读取分离**：找原话用 `history_search`；看归档目录用 `history_list`；读归档正文或锚点上下文用 `history_read`。`history_read` 不接受查询/正则/匹配模式参数。
2. **续读游标只来自上次结果**：`history_read` 的 `cursor` 必须原样使用上次返回的 `next_cursor`，并保持相同 `archive_id`/`role`；与 `anchor_card_id` 互斥。
3. **锚点与工具预览**：`anchor_card_id` 来自 `history_search` 返回的正文 `card_id`；`max_tool_chars` 只在 `include_tools=true` 时允许，且只在锚点读取时可用。工具预览不改变窗口边界，不含思考。
4. **权限与数据**：只读当前用户历史；归档不存在、跨用户或游标失效返回明确错误，不猜测或跨归档续读。`dates/list` 按上海自然日；`search` 按创建日期。
5. **分页预算**：`page_char_limit` 约束单页字符预算；截断时按 `next_offset` 或 `next_cursor` 续读。

## 结果字段

- `history_search`：`ok`、`operation`、`matches`、`total`/`total_matches`、`next_cursor`/`next_offset`、`truncated`、`has_more`、`engine`、`time_range`、`filters`。
- `history_list`：`ok`、`operation`、`dates` 或 `archives`、`total`/`has_more`/`next_offset`。
- `history_read`：`ok`、`operation`、`messages`、`next_cursor`、`has_more`、`truncated`、`archive`/`anchor`（按模式）。
