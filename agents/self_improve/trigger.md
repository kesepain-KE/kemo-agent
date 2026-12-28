# 注册信息

- **名称**: self_improve
- **职责**: 前线提取安全原话和完整主题候选。不是写入权限来源。
- **触发**: 引擎 context_compression；主智能体仅能发起 manual_review。
- **工具**: memory_search 等只读记忆查询。

# 操作信息

用户明确要求审阅时传 {"trigger":"manual_review","request":"具体审阅范围"}。返回候选，不写记忆、不转技能、不晋升。查现有事实直接用 memory_search/memory_get。后台只能依据宿主认领的 RAW；同主题使用 memory_search 的 queries 完整检索结果绑定，遵守证据与日锁。

输出 candidates；每条标题最长 40 字符。同一主题可整合相关偏好、原因、例子与近况，但不同作用范围分开。计分不按轮数、句子或属性标签折算，只由宿主核验独立来源。

核对旧主题用 memory_search(queries=[...], tier="all")；每项建议 2～4 个空格分隔的核心关键词。单个公共词命中不得直接复用，须检查命题、时效和范围。
