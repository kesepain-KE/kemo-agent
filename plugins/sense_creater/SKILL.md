# sense_creater

热创建、列出或校验全局感知模块。

## 适用范围与准备

| 工具 | 职责 |
|---|---|
| `sense_list` | 列出全局感知模块、说明、健康状态与校验结果。 |
| `sense_create` | `name`、`explain`、`sense_content` 必填；可选 `data_update` 自定义采集脚本。 |
| `sense_validate` | `name`，校验清单、引用、Python 语法、路径边界与运行时兼容性。 |

## 创建感知模块四步流程（必须遵守）

1. **判断是否需要新感知**：已有模块或主智能体可直接获取的信息不新建；纯任务方法用技能，需要双向操控用拓展。
2. **确认名称与采集目标**：名称匹配 `^[A-Za-z][A-Za-z0-9_-]{0,63}$`；说明采集什么、多久更新、给谁看；不得写入敏感凭据。
3. **确认数据模板**：`sense_content` 是初始 `sense.md`，只放适合进入 Prompt 的摘要或有界数据，不放大体积原始日志；`data_update.py` 可自定义，省略使用安全骨架。
4. **检查冲突与创建**：先 `sense_list` 查重，向用户汇总并确认后 `sense_create`；不得覆盖同名模块或扩大采集范围。

## 安全约束

- 模块目录和引用文件不得是符号链接/目录联接，也不得跳出全局感知作用域；模板、说明和代码中不得包含疑似 API Key/Token/密码。
- 默认采集骨架只实现声明的真实采集路径；未知命令返回明确错误，不伪造采集成功。
- 创建失败回滚新模块；校验失败时按 `errors` 修正后重新 `sense_validate`。

## 结果字段

`ok`、`operation`；列表返回 `count`/`modules`；创建返回 `path`/`files`/`valid`/`next_steps`；校验返回 `valid`/`errors`；失败返回 `error`（`code`/`category`/`message`/`repair_action`）。
