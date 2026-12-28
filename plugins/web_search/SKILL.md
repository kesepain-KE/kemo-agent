# web_search

Tavily 网络工具族。需要搜索最新信息、提取网页正文、爬取网站、发现站点 URL、深度研究时使用；需要 `TAVILY_API_KEY` 环境变量。

## 工具与职责

| 工具 | 职责 |
|---|---|
| `web_search` | 网络搜索。`query` 必填；支持 `search_depth`/`topic`/`time_range`/`start_date`/`end_date`/`days`/`max_results`/`answer`/`raw_content`/`include_images`/`include_image_descriptions`/`include_favicon`/`auto_parameters`/`country`/`include_domains`/`exclude_domains`/`chunks_per_source`。 |
| `web_extract` | 从已知 URL 提取正文。`urls` 必填（字符串或数组）；支持 `query`/`extract_depth`/`format`/`include_images`/`include_favicon`/`chunks_per_source`。 |
| `web_crawl` | 从入口 URL 爬取站点页面。`urls` 必填；支持提取深度/格式、深度/广度/页面上限、路径与域名过滤、`instructions`、`allow_external`。 |
| `web_map` | 发现站点 URL（站点地图）。`urls` 必填；支持深度/广度/数量、路径与域名过滤、`instructions`。 |
| `web_research` | 深度研究并生成带引用报告。`input` 必填；支持 `model`/`citation_format`/`output_schema`/`stream`。返回真实终态；超时或失败返回明确错误。 |

## 使用原则

1. **按职责选工具**：日常查询用 `web_search`，已知 URL 读正文用 `web_extract`，全站爬取用 `web_crawl`，找站点 URL 用 `web_map`，复杂课题报告用 `web_research`。
2. **参数隔离**：每个工具只接受自己职责内的参数；不要把爬取/站点地图/研究参数塞进搜索调用。
3. **时间与数量**：`time_range`/`start_date`/`end_date`/`days` 只控制搜索时间范围；`max_results` 上限 20。`raw_content`/`answer` 默认节省上下文，确需全文或深度摘要时显式开启。
4. **大结果与错误**：正文与报告有内部字符上限；模型可见结果仍受统一 100,000 字符预算约束。失败时读取 `error`（含 `code`/`message`/`retryable`），不盲目重复请求。
5. **密钥与来源**：不把 `TAVILY_API_KEY` 写入消息或输出；未配置时工具会明确报错，不要尝试绕过。

## 结果字段

- `web_search`：`ok`、`operation`、`query`、`answer`、`results`、`images`、`response_time`、`usage`。
- `web_extract`/`web_crawl`：`ok`、`operation`、`urls`/`url`、`results`、`failed_results`、`usage`。
- `web_map`：`ok`、`operation`、`url`、`urls`、`total`、`usage`。
- `web_research`：`ok`、`operation`、`topic`、`status`、`report`、`truncated`、`sources`/`usage`（流式时 `stream=true`）。
