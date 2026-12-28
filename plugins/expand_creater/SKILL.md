# expand_creater

拓展创建工具族：列出、创建或校验当前用户拓展或共享拓展。创建前必须完成必要性判断、scope/名称确认、注入层/操作层确认和冲突检查四步流程。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `expand_list` | `scope=user/shared`，列出模块、说明、健康状态与校验结果。 |
| `expand_create` | `scope`、`name`、`explain`、`injection`、`operations` 必填；可选 `open_input`（默认 true）、`start_expand`、`data_update`。 |
| `expand_validate` | `scope`、`name`，校验清单、引用、Python 语法、操控文档、路径边界与运行时兼容性。 |

## 创建拓展模块四步流程（必须遵守）

收到创建请求后不得立即调用 `expand_create`：

1. **批判性判断**：适合对接外部设备/API/服务、需要用户隔离或共享范围、需要通过 `expand_call` 操控外部能力；纯 LLM 推理优先子代理，纯任务方法优先技能，一次性任务直接执行。不需要时说明原因并给替代方案。
2. **确认 scope 和基本信息**：`user`（`users/<user>/expand/`）或 `shared`（`expand/share/`）；名称匹配 `^[A-Za-z][A-Za-z0-9_-]{0,63}$`；一句话 `explain`。不得创建 `global` 拓展。
3. **确认注入层和操作层**：`injection` 可进入主智能体 system prompt；`operations` 完整说明 `expand_call` 的 scope、模块名、指令名、参数、返回值、失败格式、产物和限制。传给 `injection`/`operations` 的正文不要重复包含 `## 注入层`/`## 操作层` 标题。采集侧 `input_data.md` 只保存适合 Prompt 的摘要或资源索引。
4. **检查冲突与创建**：先 `expand_list` 查重，检查名称/说明/两层正文/数据注入开关，向用户汇总并最终确认后 `expand_create`；不得偷偷改名、覆盖现有模块或放宽范围。成功后报告路径、根合同、`module/` 组件文件和校验结果。

## 使用原则与安全约束

- `expand_create` 原子建立根合同与可改写组件骨架，不覆盖同名目录；目录级临时写入完成后才发布，校验失败回滚新模块。
- 模块目录和清单引用文件不得是符号链接/目录联接，也不得跳出目标 scope；说明、Markdown 和自定义 Python 不得包含疑似敏感凭据，代码应从模块目录自己的 `.env` 读取密钥。
- 默认 `start_expand.py` 只真实实现面板声明的 `refresh`，未知命令返回明确错误；自定义 `start_expand` 会移除默认 action 容器。
- 模板与规范见 `template/expand/`、`knowledge/global/engineering/prompt-authoring-standard.md`。

## 结果字段

`ok`、`operation`；列表返回 `scope`/`count`/`modules`；创建返回 `path`/`files`/`valid`/`next_steps`；校验返回 `valid`/`errors`；失败返回 `error`（`code`/`category`/`message`/`repair_action`）。
