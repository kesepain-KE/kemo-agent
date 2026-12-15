# Web 界面迁移边界

生产入口为 `src/main.tsx`、`src/router.tsx` 和 `src/reference/styles/index.css`。不引入原型演示数据。页面只呈现接口返回的用户数据、空态或错误。

- `/chat` 使用真实历史、运行事件、上下文用量与手动压缩。文件预览、PDF 和图表引擎按需加载。中文直接使用源文案；其他语言首次使用时加载译文，切换档案时旧请求不得覆盖新档案。
- `/runtime` 转向 `/agents`，保留查询参数与浏览器片段，不再并行加载旧入口的三组清单。
- `/status` 由 `StatusView` 管理统计、分区查询、刷新和日志生命周期。`/tasks` 使用 `TaskHeader` 和独立的定时任务编辑器，列表轮询不重置草稿。
- 知识、记忆、子智能体、技能和任务列表尚有局部 DOM 渲染。`ReferencePage` 持有路由、Query 快照和挂载槽；编辑器与预览使用 portal，不在 body 上观察节点来回收独立 React root。
- 感知与拓展使用 `ModuleWorkbench`，外部消息使用 `MessageWorkbench`，能力市场使用 `StorePage`。

在本目录执行 `npm ci`、`npm test`、`npm run build`。构建会检查当前路由、旧入口残留、脚本体积和五个产物目录。安装 Chrome 和 Playwright 后执行 `node scripts/check-chat-rendering.mjs` 复验生产产物；浏览器用隔离 API 样例，不连接用户实例。
