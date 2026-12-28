# 工具契约 Schema 瘦身统计与能力清单

本文件记录 `refactor/tool-contracts` 分支的工具契约统计口径与不可压缩项。统计对象为模型可见的 advertised 工具；`legacy` 隐藏兼容入口不计入模型可见契约。

## 复核命令

```text
python .github/scripts/tool_schema_stats.py --base d5f9d437 --markdown
```

统计口径：工具数；每个工具 `input_schema` 的 compact JSON（`ensure_ascii=False, separators=(",", ":")`）字符数；`description-stripped floor` 为递归移除所有 `description` 字段后的结构字符数；`tool description chars` 为工具级 `description` 字符数。

## 汇总

| 指标 | 基线 d5f9d437 | 当前 | 变化（相对基线） |
|---|---:|---:|---:|
| 模型可见工具数 | 23 | 114 | +91 |
| `input_schema` compact JSON 字符 | 39,709 | 59,516 | +19,807（+49.88%） |
| 递归移除全部 `description` 后结构字符 | — | 56,816 | 结构下界 |
| 工具级 `description` 字符 | — | 1,326 | 已收敛为单句 |

说明：当前 `input_schema` 总量 59,516，高于基线 39,709，增加 19,807（+49.88%）；相对瘦身前 72,895 减少 13,379（-18.35%）。本次达成的是单工具不再平铺无关 action 参数、Schema 描述冗余下降，不宣称总体 token 下降。原因是 114 个模型可见工具的结构下界已达到 56,816：每个工具仍保留完整参数、类型、`required`、`additionalProperties`、`allOf`/`oneOf`/`not`、`enum`/`const`、`default`、数值/字符串约束、`items` 与 `x-kemo-*` 归一化声明。即使删除全部字段描述，结构下界仍高于基线 17,107 字符。要低于基线只能合并工具、删除有效参数或放宽校验，均不在本轮范围。当前仅保留 2,700 字符的字段描述（含 JSON 键开销），均为不能从字段名、类型、枚举、约束或默认值直接推断的语义。

## 每插件统计

| plugin | tools | schema chars | stripped floor | tool description chars |
|---|---:|---:|---:|---:|
| memory_manage | 8 | 6,880 | 6,588 | 80 |
| file | 15 | 5,988 | 5,575 | 190 |
| kemo_graph_read | 8 | 4,734 | 4,734 | 112 |
| task_time | 6 | 4,371 | 3,890 | 70 |
| kemo_graph_write | 9 | 4,353 | 4,262 | 122 |
| web_search | 5 | 4,154 | 3,858 | 45 |
| multimodal | 9 | 3,816 | 3,816 | 57 |
| history_search | 3 | 3,559 | 3,329 | 41 |
| subagent_dispatch | 9 | 3,413 | 3,124 | 116 |
| task_plan | 13 | 3,369 | 3,290 | 133 |
| skill_creater | 6 | 2,590 | 2,590 | 38 |
| shell | 6 | 2,570 | 2,458 | 78 |
| user_decision | 1 | 1,677 | 1,580 | 17 |
| todo | 1 | 1,570 | 1,473 | 19 |
| network | 2 | 1,215 | 1,215 | 18 |
| wait_for_condition | 1 | 1,212 | 1,112 | 20 |
| expand_creater | 3 | 918 | 918 | 34 |
| store_manage | 1 | 880 | 880 | 16 |
| external_message | 2 | 602 | 602 | 28 |
| attach_media | 1 | 575 | 486 | 26 |
| sense_creater | 3 | 561 | 561 | 36 |
| expand_call | 1 | 299 | 299 | 16 |
| get_current_time | 1 | 210 | 176 | 14 |

## 旧工具到新工具映射

| 旧工具 | 新工具 / 保留 |
|---|---|
| attach_media | attach_media |
| expand_call | expand_call |
| expand_creater | expand_list, expand_create, expand_validate |
| external_message | send_message, send_file |
| file | read_file, write_file, append_file, edit_file, edit_lines, search_files, find_files, list_dir, tree_dir, file_info, apply_patch, move_path, copy_path, make_dir, delete_path |
| get_current_time | get_current_time |
| history_search | history_search, history_list, history_read |
| kemo_graph_read | graph_status, graph_query, graph_documents, graph_view, graph_entity, graph_cache, graph_logs, graph_projects |
| kemo_graph_write | graph_activate, graph_sync, graph_ingest, graph_import, graph_documents_write, graph_cache_write, graph_maintenance, graph_projects_write, graph_entity_write |
| memory_manage | memory_search, memory_list, memory_get, memory_add, memory_update, memory_archive, memory_forget, memory_maintain |
| multimodal | analyze_image, generate_image, edit_image, transcribe_audio, generate_speech, convert_speech, analyze_video, generate_video, analyze_file |
| network | http_request, read_url |
| sense_creater | sense_list, sense_create, sense_validate |
| shell | exec, process_read, process_write, process_status, process_cancel, process_resize |
| skill_creater | skill_list, skill_get, skill_validate, skill_create, skill_update, skill_delete |
| store_manage | store_manage |
| subagent_dispatch | agent_spawn, agent_define, agent_list, agent_status, agent_result, agent_guide, agent_resume, agent_cancel, agent_split |
| task_plan | plan_view, plan_list, plan_edit, plan_revise_remaining, plan_step_done, plan_step_fail, plan_step_retry, plan_step_reset, plan_step_skip, plan_abort, plan_approve, plan_pause, plan_resume |
| task_time | schedule_list, schedule_get, schedule_history, schedule_create, schedule_update, schedule_delete |
| todo | todo |
| user_decision | user_decision |
| wait_for_condition | wait_for_condition |
| web_search | web_search, web_extract, web_crawl, web_map, web_research |

## 未删能力清单

- `file`：文本读写/追加/编辑/按行编辑、内容与名称搜索、目录列表/树、路径元数据与哈希（`file_info` 合并旧 stat/exists/hash）、多文件补丁、移动/复制/建目录/删除文件；旧 `file` 隐藏兼容入口保留。
- `shell`：前台与后台执行、PTY 交互、增量读取、写入按键、状态/取消/缩放；旧 `shell` 隐藏兼容入口保留。
- `network`：HTTP GET/POST/PUT/PATCH/DELETE 与网页正文读取（direct/reader 策略、私密 URL 边界）；旧 `network` 隐藏兼容入口保留。
- `memory_manage`：检索（title/content/all/批量/结构化筛选）、列表、读取（含 sources/neighbors）、新增、修改、可恢复归档、正式遗忘、批量维护；旧 `memory_manage` 隐藏兼容入口保留。
- `history_search`：search/list/dates/read、分页游标与锚点上下文、工具卡预览参数；旧 `history_search` 隐藏兼容入口保留。
- `kemo_graph_read`：status/query/documents/view/entity/cache/logs/projects 全部只读操作；`refresh`/`scan` 移至 `graph_maintenance`；旧 `kemo_graph_read` 隐藏兼容入口保留。
- `kemo_graph_write`：activate/initialize/deactivate/sync/ingest/upload/import_file/documents(update/delete/move)/cache(clear)/maintenance(summarize/organize_graph/cleanup_recycle/refresh/scan)/projects(create)/entities(delete)；重复连字符别名已移除；旧 `kemo_graph_write` 隐藏兼容入口保留。
- `web_search`：search/extract/crawl/map/research；旧 `web_search` 隐藏兼容入口保留。
- `multimodal`：图片/视频/文件理解、图片生成/编辑、音频转写/生成/转换、视频生成；角色与输入资产边界保留；旧 `multimodal` 隐藏兼容入口保留。
- `subagent_dispatch`：spawn/define/list/status/result/guide/resume/cancel/split，保留预算、恢复、取消、拆分与终态区分；旧 `subagent_dispatch` 隐藏兼容入口保留。
- `task_plan`：view/list/edit/revise_remaining/step_done/step_fail/step_retry/step_reset/step_skip/abort/approve/pause/resume；旧 `task_plan` 隐藏兼容入口保留。
- `task_time`：list/get/history/create/update/delete；保留 cron 字段、重试与超时嵌套配置、`clear_*` 互斥；旧 `task_time` 隐藏兼容入口保留。
- `expand_creater`、`sense_creater`、`skill_creater`：list/create/validate 与 skill list/get/validate/create/update/delete 全部保留；旧入口隐藏兼容。
- `external_message`：send_message/send_file 与外发路径/确认/送达状态边界保留；旧入口隐藏兼容。
- `attach_media`、`get_current_time`、`expand_call`、`store_manage`、`todo`、`user_decision`、`wait_for_condition`：保留单工具及全部参数、条件校验与结果字段。

## 本轮瘦身范围

仅调整各插件 `plugin.yaml` 中模型可见工具的 `description` 与 `input_schema` 内 `description` 文案；未删除参数、未放宽 `required`/`additionalProperties`/`allOf`/`oneOf`/`not`/`enum`/`const`/`default`/数值与字符串约束，未改工具名与 handler。`legacy` 隐藏块保持原样。
