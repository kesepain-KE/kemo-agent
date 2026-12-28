# kemo_graph_write

Kemo Graph 写入工具族：生成 `global:kemo_graph` 的受限写操作参数（真实调用走 `expand_call`）。只有 `admin_users` 可以生成写操作参数；删除/清理等必须先获得用户明确确认。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `graph_activate` | `mode=activate/initialize/deactivate`（默认 activate），可选 `library_ids`。 |
| `graph_sync` | 同步已注册 source_roots；可选 `library_ids`，`confirm_deletions` 默认 false（默认不传播删除）。 |
| `graph_ingest` | 单个 `library_ids`；可选 `paths` 精确 Markdown 路径、`mode=graph/rag/both`（默认 both）。 |
| `graph_import` | 单个 `library_ids`；`path`（本地文件导入）或 `filename`+`content`（内联上传）二选一；`ingest_after_import` 默认 false。 |
| `graph_documents_write` | 单个 `library_ids`；`document_action=update/delete/move`。update 需 `source_id`+`content`；delete 需 `source_id`；move 需 `source_id` 或 `source_ids` 二选一。 |
| `graph_cache_write` | 单个 `library_ids`；`cache_action=clear`，可选 `stale_only`。 |
| `graph_maintenance` | 单个 `library_ids`；`maintenance_action=summarize/organize_graph/cleanup_recycle/refresh/scan`（规范名，不接受连字符别名）；`use_llm`/`summarize` 默认 true，`force` 默认 false。 |
| `graph_projects_write` | 单个 `library_ids`；`project_action=create`，必须提供 `name`。 |
| `graph_entity_write` | 高级写操作：单个 `library_ids`；`entity_kind=node/relation`，`entity_action=delete`，按类型必须带 `node_id` 或 `edge_id`。 |

## 使用原则

- 输出是给 `expand_call` 的受限参数（`tool=expand_call`、`arguments`、`warning`），不是直接执行结果；按返回参数调用 `expand_call`。
- 写操作需要图谱管理员身份；`sync` 的 `confirm_deletions`、`cleanup_recycle` 的 `force`、文档/实体删除等必须按用户明确确认执行，不能替用户扩大授权。
- `documents.move` 单篇至少提供 `filename` 或 `project`；批量 `source_ids` 不支持 `filename`/`expected_relative_path`。
- `graph_maintenance` 的 `refresh`/`scan` 是原只读工具迁入的副作用操作，仍按写权限与管理范围控制。
- 长任务/导入/同步的后续状态用 `graph_status(view="jobs"/"service_status")` 核对，不把生成参数当作任务完成。

## 结果字段

`ok`、`operation`、`tool`（`expand_call`）、`arguments`、`warning`；失败返回 `error`（`code`/`category`/`message`/`repair_action`）。
