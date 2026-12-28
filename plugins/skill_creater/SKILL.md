# skill_creater

技能管理工具族：安全列出、读取、校验、创建、更新或删除当前用户技能及共享技能，支持全文 `content` 或结构化 `title+description+instruction/tool_schema` 两种写入方式。创建前必须执行四步确认流程。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `skill_list` | `scope=agent_create/user_create/shared`，列出技能。 |
| `skill_get` | `scope`+`name`，读取技能内容与校验信息。 |
| `skill_validate` | `scope`+`name`，校验技能格式与安全门禁。 |
| `skill_create` | `scope`+`name`；全文 `content` 或结构化 `title+description+instruction/tool_schema` 二选一；自动技能可带 `source_memories`。 |
| `skill_update` | `scope`+`name`；写入模式同 create，只替换 `SKILL.md` 并保留其他文件。 |
| `skill_delete` | `scope`+`name`，删除整个技能目录；删除前必须确认所有配套内容。 |

## 作用域与权限

- `agent_create`：智能体生成的当前用户技能；主智能体和 `self_improve` 可使用。
- `user_create`：用户自建当前用户技能；由主智能体使用。
- `shared`：跨用户共享技能；由主智能体使用。
- `self_improve` 只能访问 `agent_create`，不能访问 `user_create` 或 `shared`；`memory_temporary_important` 只允许受控 `skill_retry` 写入 `agent_create`，且 `source_memories` 必须与待办来源完全一致。

## 创建技能四步流程（必须遵守）

1. 判断是否真的需要技能：一次性任务直接执行；需要独立推理循环用子代理；对接外部系统用拓展模块。
2. 确认 scope：`agent_create`、`user_create` 或 `shared`。
3. 确认技能名称、标题、描述及指令正文；`instruction` 与 `tool_schema` 二选一；全文模式与结构化模式不得混用。
4. 先 `skill_list` 查重，向用户最终确认后 `skill_create`，再报告创建结果。写入前检查疑似敏感凭据；格式校验失败自动回滚。

## 技能与记忆联动（仅用户主动发起时）

用户主动要求创建、修改或升级 `user_create`/`shared` 技能时，若主题已有相关记忆，主智能体必须先提醒用户：

1. 用 `memory_search`（`tier=all`，`queries` 批量或 `query` 单条）查询该技能主题相关记忆（技能名、主题关键词 2～4 个）；
2. 命中后向用户说明找到的条目，并询问是否融合或整理；
3. 默认保留记忆，不删除；只有用户明确同意后才处理；拒绝后不重复询问同一技能。
4. `self_improve` 后台自动创建技能不适用本节。

## 技能目录与自动生命周期

- 技能目录是自由工作区；可用正常文件工具添加任意配套文件，框架不会自动注入或执行；`skill_update` 只替换 `SKILL.md`，`skill_delete` 删除整个目录。
- `self_improve` 创建前先 `skill_list`，对相近标题用 `skill_get` 核对完整正文；同内容自动复用，同名不同内容使用稳定摘要后缀，形似但非完全相同返回 `valid=false, deferred=true, deduplication.resolution=needs_similarity_review`，不是成功创建回执。
- 自动产物必须包含有实质内容的「何时使用」「步骤（至少两项）」「失败处理」章节；`source_memories` 由宿主核对并写入溯源；来源修正/删除/到期使技能 stale，不自动删除。

## 结果字段

`ok`、`operation`；列表/读取/校验返回对应 `scope`/`name`/`skills`/`content`/`valid`/`errors`；创建/更新返回 `path`/`valid`（自动生成时含 `provenance`/`deduplication`）；删除返回 `deleted`；失败返回 `error`（`code`/`category`/`message`/`repair_action`）。
