import { t } from '../i18n'
import type { ContextCompressionMode } from '../types/api'
import { advancedGroups } from './AdvancedSettings'
import { agentModelFields, multimodalFields, settingsTabs, type ProviderType, type SettingsTab } from './settingsSupport'
import { ecosystem } from './siteMeta'

export type SearchScope = { windows: boolean; provider?: ProviderType; compression?: ContextCompressionMode }
type Entry = { title: string; keywords?: string; description?: string }
type Group = { title: string; fields: (string | Entry)[] }
export type SettingHit = { tab: SettingsTab; title: string; section: string; category: string; score: number }

const group = (title: string, ...fields: Group['fields']): Group => ({ title, fields })
const item = (title: string, keywords: string): Entry => ({ title, keywords })

// Index labels and keys only. Do not mount inactive panels or inspect user values.
function sections({ windows, provider, compression }: SearchScope): Record<SettingsTab, Group[]> {
  return {
    appearance: [
      group('界面语言', item('网页语言', 'web_ui.language')),
      group('界面主题', item('网页主题', 'web_ui.theme 高级白 高级黑 light dark')),
      group('网页背景', item('启用背景', 'web_ui.background 上传背景 更换背景 清除背景 壁纸 视频'),
        item('遮罩强度', 'overlay_opacity'), item('背景模糊', 'blur'), item('UI 透明度', 'ui_opacity'), item('UI 毛玻璃', 'ui_blur')),
      group('界面字号', item('全局界面比例', 'web_ui.font_size 字体大小')),
      ...(windows ? [group('运行结束音效'), group('运行失败音效')] : []),
    ],
    provider: [
      group('核心连接', item('Provider 类型', 'provider.type chat kemo'), item('模型', 'provider.model 主对话模型 模型目录'),
        item('Base URL', 'provider.base_url 接口地址'), item('API Key', 'provider.api_key 密钥'),
        item('密钥环境变量', 'provider.api_key_env'), item('流式输出', 'provider.stream SSE'),
        item('思考强度', 'provider.reasoning_effort 推理'), item('主模型支持图片输入', 'provider.supports_image_input'),
        ...(provider === 'kemo' ? [item('主模型支持音频输入', 'provider.supports_audio_input'),
          item('主模型支持视频输入', 'provider.supports_video_input'), item('主模型支持普通文件输入', 'provider.supports_file_input')] : [])),
      group('子智能体模型', ...agentModelFields.map(f => ({ ...item(f.label, 'agent_models.' + f.key), description: f.description }))),
      group('多模态模型', item('图片路由', 'multimodal_routing.vision'),
        ...multimodalFields.map(f => ({ ...item(f.label, 'multimodal_models.' + f.key), description: f.description }))),
    ],
    users: [group('当前用户'), group('可切换用户')],
    memory: [
      group('CardStream 上下文', item('Token 上限', 'agents.token_limit 窗口容量'), '实际模式',
        item('压缩模式', 'agents.context_compression_mode fixed_ratio soft_limit auto 固定比例 手动软上限 自动阈值'),
        item(compression === 'soft_limit' ? '活跃上下文软上限' : '压缩阈值', 'agents.max_active_context_tokens 软上限 压缩阈值'),
        item('历史压缩比例', 'agents.token_compression_ratio'), item('输出预留', 'agents.output_reserve')),
      group('记忆注入', item('记忆模式', 'memory.profile 陪伴 工作'), item('自动注入记忆', 'memory.prompt_injection'),
        item('注入临时层级记忆', 'memory.temporary_prompt_injection'), item('注入永久层级记忆', 'memory.permanent_prompt_injection'),
        item('热画像取材', 'memory.portrait_sources'), item('注入临时重要记忆', 'memory.important_prompt_injection'),
        item('周记忆上限', 'memory.temporary_injection_limits.seven_days'), item('月记忆上限', 'memory.temporary_injection_limits.one_month'),
        item('半年记忆上限', 'memory.temporary_injection_limits.half_year')),
    ],
    permissions: [
      group('知识库开关', item('使用共享知识库', 'knowledge.use_shared'), item('使用全局知识库', 'knowledge.use_global')),
      group('来源白名单', item('拓展数据注入', 'expand.prompt_injection'), item('感知数据注入', 'perception.prompt_injection'),
        item('共享技能白名单', 'skills.shared_whitelist'), item('共享拓展白名单', 'expand.shared_whitelist'),
        item('全局拓展白名单', 'expand.global_whitelist'), item('全局感知白名单', 'perception.global_whitelist'), item('插件白名单', 'plugins.whitelist')),
      group('插件操作权限', item('允许的插件操作', 'plugins.permissions 读取 写入 删除 外部访问')),
    ],
    runtime: [
      group('工具执行', item('工具调用超时（秒）', 'tools.timeout'), item('单个工具最大连续使用上限', 'tools.consecutive_identical_call_limit'),
        item('工具参数异常重试次数', 'tools.invalid_tool_arguments_retries'), item('连续工具失败上限', 'history.consecutive_tool_fail_limit')),
      group('任务计划', item('自动接受任务计划', 'task_plan.auto_accept'), item('审批超时后继续执行', 'task_plan.auto_accept_on_timeout'),
        item('交互式决策', 'interactive_decisions.enabled'), item('任务计划最大步骤', 'task_plan.max_steps')),
      group('调度与超时', item('定时任务历史保留天数', 'cron.history_retention_days'), item('闲置会话兜底阈值（秒）', 'cron.session_idle_close_seconds'),
        item('Cron 轮询间隔（秒）', 'cron.poll_interval'), item('代理默认超时（秒）', 'agent_runtime.default_timeout')),
      group('Provider 并发控制', item('Provider 最大重试次数', 'provider_runtime.max_retries'),
        item('最大并发请求数', 'provider_runtime.max_concurrent_requests'), item('信号量等待超时（秒）', 'provider_runtime.request_semaphore_timeout')),
      group('Web 与消息并发', item('单用户最大并发聊天', 'web.max_concurrent_chats'), item('Web 排队槽位上限', 'web.max_pending_chats'),
        item('Web 排队超时（秒）', 'web.pending_chat_timeout'), item('消息路由队列上限', 'message.max_queued_messages')),
      group('子代理队列与 Cron 退避', item('子代理队列上限', 'agent_runtime.queue_maxsize'), item('Cron 自动退避', 'cron.avoid_congestion'),
        item('退避触发阈值', 'cron.congestion_threshold_ratio')),
      group('重启智能体'),
    ],
    advanced: advancedGroups.map(g => group(g.title, ...g.fields.map(f => ({
      title: f.title, keywords: f.path, description: f.description,
    })))),
    version: [
      group('当前版本', '项目', '正式版本', '配套 Kemo 网关', '版本结构', '页面能力'),
      group('配置 Schema 版本', '配置结构版本', '卡片目标 Schema', '记忆目标 Schema', '记忆实际 Schema'),
      group('组件版本'), group('云端版本检查'),
    ],
    about: [
      group('项目入口', '项目仓库', '在线文档', '问题反馈', '更新记录'),
      group('技术栈', item('后端', 'Python FastAPI Starlette Pydantic SQLite'), item('前端', 'React TypeScript Vite TanStack Query'),
        item('运行与部署', 'Windows Linux macOS Docker'), item('随包原生组件', 'fd simple cppjieba')),
      group('Kemo 生态', ...ecosystem.map(([name, label]) => item(label, name))),
    ],
    licenses: [group('项目许可'), group('清单概览'), group('组件清单', '搜索组件', '组件来源', '许可证筛选'), group('随包声明')],
    developer: [group('开发者与维护者'), group('项目理念'), group('公开链接', 'GitHub', '个人网站', '联系邮箱'), group('参与贡献'), group('致谢')],
  }
}

const normalize = (text: string) => text.normalize('NFKC').toLowerCase().replace(/[\s._-]+/g, '')

export function searchSettings(query: string, scope: SearchScope) {
  const words = query.trim().split(/\s+/).map(normalize).filter(Boolean)
  const hits: SettingHit[] = []
  if (!words.length) return hits
  const groups = sections(scope)
  for (const { id: tab, label: category } of settingsTabs) {
    const add = ({ title, keywords = '', description = '' }: Entry, section = '') => {
      const names = [normalize(t(title)), normalize(title)]
      const primary = [...names, normalize(keywords)].join(' ')
      const text = [primary, t(category), category, t(section), section, t(description), description].map(normalize).join(' ')
      if (!words.every(word => text.includes(word))) return
      const score = names.includes(words.join('')) ? 0 : words.every(word => primary.includes(word)) ? 1 : 2
      hits.push({ tab, category, section, title, score })
    }
    add({ title: category })
    for (const section of groups[tab]) {
      add({ title: section.title })
      for (const field of section.fields) add(typeof field === 'string' ? { title: field } : field, section.title)
    }
  }
  return hits.sort((a, b) => a.score - b.score)
}
