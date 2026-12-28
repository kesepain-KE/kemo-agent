# kemo_graph_read

Kemo Graph 只读工具族：生成 `global:kemo_graph` 的受限只读操作参数（真实调用走 `expand_call`）。refresh/scan 等副作用操作已移至写入/维护面。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `graph_status` | `view=configuration/libraries/overview` 读取本地注册表与配置；`view=service_status/jobs` 生成状态/作业查询参数。 |
| `graph_query` | `query` 必填，`mode=graph/rag/hybrid/answer/global`（默认 hybrid），可选 `library_ids`。 |
| `graph_documents` | `library_ids` 必须且只能 1 个；`document_action=list/content`（默认 list）；`content` 必须带 `source_id`；list 支持 `page`/`page_size`/`project`/`search`/`graph_status`/`rag_status`/`include_summary`。 |
| `graph_view` | `library_ids` 1 个；`graph_action=full/visualization_meta/visualization_nodes/visualization_edges/neighborhood`；`neighborhood` 必须带 `node_id`，支持 `depth`/`direction`/`edge_limit`；支持 `expected_revision`。 |
| `graph_entity` | `entity_kind=node/relation`；`node` 必须带 `node_id`，`relation` 必须带 `edge_id`；`entity_action=get`。 |
| `graph_cache` | `cache_action=list/show`；`show` 必须带 `cache_key`。 |
| `graph_logs` | 仅管理员；`log_category=internal/query/terminal`、`log_date`、`limit`。 |
| `graph_projects` | `library_ids` 1 个，`project_action=list`。 |

## 使用原则

- 仅用户明确要求时查询；同一轮默认合并一次，“继续/下一步/重来”不触发新查询。
- 输出是给 `expand_call` 的受限参数（含 `tool=expand_call`、`arguments`、`warning`），不是直接执行结果；按返回参数调用 `expand_call`。
- 私有/未授权图谱库返回明确权限错误；日志、配置等管理员信息仅管理员可读。不要绕过 `library_ids` 校验或编造库 ID。
- `refresh`/`scan` 已不属于只读工具，使用 `graph_maintenance`。

## 结果字段

`ok`、`operation`、`tool`（`expand_call`）、`arguments`（`scope/module/command/params`）、`warning`；配置读取返回 `module/libraries` 等；失败返回 `error`（`code`/`category`/`message`/`repair_action`）。
