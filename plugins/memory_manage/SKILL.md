# memory_manage

记忆工具族。查询、增改与自主整理当前档案记忆；关闭注入不关闭工具。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `memory_search` | 单条文本检索（`query` + `fields=all/title/content`）、批量检索（`queries`），或按 `tiers`/`domains`/`tags`/`validity`/`importance`/`confidence`/`sort_by` 结构化筛选。支持 `match_mode=fulltext`（四层碎片中文分词+BM25）。 |
| `memory_list` | 按 `tier` 列出记忆条目，支持分页、`compact` 与 `include_content`。 |
| `memory_get` | 读取单条记忆；`memory_ref`（canonical `tier:filename`）或 `tier`+`filename`。`relation=sources` 查历史坐标，`relation=neighbors` 用 `id` 查关联。 |
| `memory_add` | 新增片段；临时记忆只从 `seven_days` 开始，长期约定写 `permanent`。 |
| `memory_update` | 修改正文/文件名/类型；需要最近读取回执的版本或 `id`+`revision`。 |
| `memory_archive` | 可恢复归档；返回 `archived=true`、`forgotten=false`。 |
| `memory_forget` | 正式遗忘；只在用户明确要求遗忘具体条目时使用，返回与归档不同的回执。 |
| `memory_maintain` | 用 `changes` 批量整理（merge/split/compact/classify/link/unlink/archive/repair）；不传顶层定位参数。 |

## 使用原则

1. **先查再写**：`add` / `edit` 前先检索同主题，先用 `memory_search`/`memory_get` 查询；修改已有条目必须引用最近读取回执的版本，禁止猜测 `id`/`revision`。
2. **层级与权限**：`important` 是只读热画像，禁止通过本工具直接写入或删除；临时层只允许写入 `seven_days`，晋升由框架按证据执行。`all` 表示四个碎片层，不含 `important`。
3. **归档与遗忘分离**：日常清理用 `memory_archive`（可恢复归档）；只有用户明确要求遗忘具体条目才用 `memory_forget`。不把遗忘说成删除原始对话或外部副本。
4. **整理边界**：`memory_maintain` 的每一项独立回执，冲突项跳过；永久改名用带版本的 `memory_update`；`repair` 仅修复临时层标题。
5. **检索模式**：相关正文优先显式 `match_mode=fulltext`；`keywords` 保留覆盖率评分；`regex=true` 时优先于 `match_mode`。关闭注入不影响工具可用性。

## 结果字段

- 通用：`ok`、`operation`、`error`（含 `code`/`category`/`message`/`repair_action`）。
- 检索/列表：`matches`/`entries`/`results`、`total`/`total_matches`、`next_offset`/`next_cursor`、`truncated`/`has_more`。
- 读取/写入：`memory_ref`、`tier`、`filename`、`id`、`revision`、`content`；归档返回 `status`/`archived`/`archive_id`/`forgotten=false`；遗忘返回 `status`/`retired`/`forgotten`。
