# 注册信息

- **名称**: memory_temporary_important
- **职责**: 按许可整理热画像、标签和关联；仅定时任务可提议重组临时和永久记忆碎片，由宿主校验落库。
- **触发**: 默认每三小时检查；记忆页或明确委托可手动更新。

# 操作信息

主智能体用 agent_spawn(agent=memory_temporary_important) 传 {"trigger":"periodic_scan"}，不自报来源或版本。后台按宿主提供的完整分页重建。主智能体不得传 fragment_maintenance 或自报碎片修改权限。仅内部 skill_retry 可处理已核准技能待办。删除和撤权立即阻断；普通失效和可定位的纠正按段提示。宿主冻结清单并按 page_char_limit=80000 提供完整正文（include_content=true）；不得再对全部结果逐条 `memory_get`。

巡检每页同时受 40 条上限约束。逐条覆盖宿主标注的 classification_required：classify 或说明原因的 deferred。仅调度器持有租约且画像版本有效时可发起 classification_only 补办，不写画像。以宿主回执的 classification_pending 判断是否仍有待办，不能只看画像发布结果。
