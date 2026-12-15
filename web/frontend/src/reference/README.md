# 现有业务页面

本目录参与生产构建。ReferencePage 负责路由数据、页头、编辑器与清理，任务、知识、记忆、智能体、技能和状态页由 React 组件管理。轮询只更新查询快照，不替换页面；页面按档案和会话隔离草稿。旧模块入口仍由 runtime.js 承接，局部对话框和记忆溯源保留原有清理机制。runtimeModules.tsx 只负责保留查询参数的旧地址跳转。

任务清理、记忆溯源及拓展预览与各自的业务模块一起维护。公共图标组件在 components/KemoIcon.tsx，与这里的 icons.js 共用 SVG 定义；文件页在 pages/FilesPage.tsx。新增页面优先使用 React，迁移时保留原有行为回归和构建入口检查。
