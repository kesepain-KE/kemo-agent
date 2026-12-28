# file

文件工具族。提供读取、写入、追加、编辑、搜索、目录枚举、信息、多文件补丁与复制/移动/删除。无沙箱限制，只处理当前获准的路径和内容；先确定是查看还是修改。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `read_file` | 读取文本文件；可指定 `start_line`/`end_line`/`tail`/`max_lines`/`max_bytes`/`encoding`。返回 `encoding`、`newline`、`total_lines`、`truncated`、`next_start_line`。 |
| `write_file` | 创建或显式覆盖文件；已有文件默认拒绝覆盖，必须 `overwrite=true`。可带 `expected_sha256` 版本栅栏。 |
| `append_file` | 追加内容；可带 `expected_sha256` 版本栅栏。 |
| `edit_file` | 唯一文本替换：`old_text` 必须恰好匹配一次（或 `replace_all=true`）；匹配 0 次、多次、old/new 相同分别返回可恢复错误。 |
| `edit_lines` | 高级行级编辑：`insert`/`replace_line`/`replace_range`/`delete_line`/`delete_range`；行级替换/删除需 `expected_old_text`，`insert` 需 `expected_sha256`。 |
| `search_files` | 内容搜索，支持 `regex`、`file_glob`、`context_lines`、`max_results`、`include_hidden`。 |
| `find_files` | 按文件名/路径搜索，支持通配符或正则模式与 `limit`。 |
| `list_dir` | 目录当前页，支持 `limit`/`offset`/`include_hidden`。 |
| `tree_dir` | 目录树当前页，支持 `max_depth`/`max_entries`/`offset`/`include_hidden`。 |
| `file_info` | 合并存在性、类型、大小、时间与哈希（`algorithm` 默认 `sha256`）。 |
| `apply_patch` | 多文件补丁：`*** Begin Patch ... *** End Patch`，支持 `Add File`/`Update File`/`Delete File`/`Move to`；先全量预检并生成 diff，再顺序写入。失败返回每文件状态与明细，**不假装事务原子**。 |
| `move_path` | 移动文件或目录；`dst_path` 必填，目标已存在默认拒绝，需 `overwrite=true`。 |
| `copy_path` | 复制文件或目录；`dst_path` 必填，目录需 `recursive=true`。 |
| `make_dir` | 创建目录；`recursive` 默认 `true`，`false` 要求父目录已存在。 |
| `delete_path` | 删除文件（不可删除目录）。 |

## 使用原则

1. **未知大文件先检查**：先用 `file_info` 查看大小，再用 `read_file` 分段读取。单次模型可见结果受 100,000 字符统一预算限制；`truncated=true` 时沿 `next_start_line` 续读。
2. **小改动禁止整文件覆盖**：已有文件修改优先 `edit_file` 或 `edit_lines`，不要用 `write_file` 重写全文；确实覆盖时显式 `overwrite=true`，并尽量带 `expected_sha256`。
3. **读取后编辑**：`edit_lines` 必须使用最近一次 `read_file` 返回的 `lines` 原文与行号；行级替换/删除必须传 `expected_old_text`，`insert` 必须传 `expected_sha256`。冲突后重新读取，禁止猜行号继续修改。
4. **多文件改动用 apply_patch**：补丁先解析并全量预检（含 `expected_files` 哈希校验）；预检失败不写入任何文件。执行阶段若某文件写入失败，已写入文件不回滚，结果会返回 `partial=true` 与每文件 `applied`/`failed`/`skipped` 状态。
5. **目录操作先确认范围**：移动、复制、删除前先用 `list_dir`/`tree_dir` 查看范围；分页结果带 `total`、`has_more`、`next_offset`，不能把当前页当完整目录。
6. **编码与换行**：读取识别 BOM、UTF-8 或系统编码；写入默认 UTF-8，追加默认沿用现有文件编码；行编辑保留原文件编码、BOM 与 LF/CRLF/CR 风格。
7. **删除边界**：`delete_path` 只删除文件；目录删除使用系统命令并先确认范围。

## 结果字段

- 通用：`ok`、`operation`、`path`、`error`（失败时含 `code`/`message`/`repair_action`）。
- 读取：`content`（范围模式为字符串数组）、`lines`、`start_line`/`end_line`、`total_lines`、`encoding`、`newline`、`truncated`、`next_start_line`、`sha256`。
- 写入/追加/编辑：`size`、`sha256`、`before_sha256`/`after_sha256`、`created`/`overwritten`、`changed`、`replacements`、`preview`、`newline_style`。
- 搜索/目录：`results`、`entries`/`items`、`total`、`returned`、`offset`、`limit`、`next_offset`、`has_more`、`truncated`。
- 补丁：`preflight_ok`、`atomic=false`、`partial`、`applied_count`、`failed_count`、`files[]`（含 `action`/`status`/`diff`/`error`）与合并 `diff`。
