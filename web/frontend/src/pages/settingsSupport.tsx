import { t as tr, useLanguage } from '../i18n'
import { useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { usePopoverMotion } from '../hooks/useTransitionPresence'
import { useAnchoredPopover } from '../hooks/useAnchoredPopover'
import { SaveButton } from '../components/SaveButton'
import { KemoIcon } from '../components/KemoIcon'
import type { ContextCompressionMode, KemoModelCapabilitiesResponse } from '../types/api'
import { normalizeKemoReasoningEffort, normalizeReasoningEffort, type ReasoningEffort } from '../reasoningEffort'
import { useUiStore } from '../store/ui'

export type SettingsTab = 'appearance' | 'provider' | 'users' | 'memory' | 'permissions' | 'runtime' | 'advanced' | 'version' | 'about' | 'licenses' | 'developer'
export type ProviderType = 'chat' | 'kemo'
export type VisionRoutingMode = 'auto' | 'main' | 'dedicated'
export type MultimodalKey = 'vision' | 'image_generation' | 'image_edit' | 'audio_transcription' | 'speech_generation' | 'speech_to_speech' | 'video_understanding' | 'video_generation' | 'file_understanding'
export type AgentModelProfile = 'default' | 'cheap' | 'reasoning'
export type RestartState = 'idle' | 'confirming' | 'confirming-force' | 'restarting' | 'waiting' | 'failed'

export const MAX_TOOL_ARGUMENT_RETRIES = 8

export interface SettingsModelOption {
  id: string
  provider_id: string
  provider_model: string
  task?: string
  source: 'chat' | 'kemo'
}

export interface UserConfigDraft {
  provider: { type: ProviderType; model: string; base_url: string; api_key: string; api_key_env: string; stream: boolean; reasoning_effort: ReasoningEffort; supports_image_input: boolean; supports_audio_input: boolean; supports_video_input: boolean; supports_file_input: boolean }
  agent_models: Record<AgentModelProfile, string>
  multimodal_models: Record<MultimodalKey, string>
  multimodal_routing: { vision: VisionRoutingMode }
  memory: { profile?: string; portrait_sources?: string[]; tiered_prompt_injection: boolean; important_prompt_injection: boolean; temporary_injection_limits: { seven_days: number; one_month: number; half_year: number } }
  knowledge: { use_shared: boolean; use_global: boolean }
  skills: { shared_whitelist: string[] }
  expand: { shared_whitelist: string[]; global_whitelist: string[]; prompt_injection: boolean }
  perception: { global_whitelist: string[]; prompt_injection: boolean }
  plugins: { whitelist: string[]; permissions: string[] }
  task_plan: { auto_accept: boolean; auto_accept_on_timeout: boolean }
  interactive_decisions: { enabled: boolean }
}

export interface GlobalConfigDraft {
  agents: { token_limit: number; context_compression_mode: ContextCompressionMode; max_active_context_tokens: number; token_compression_ratio: number; output_reserve: number }
  memory: { prompt_injection: boolean }
  tools: { timeout: number; consecutive_identical_call_limit: number; invalid_tool_arguments_retries: number }
  history: { consecutive_tool_fail_limit: number }
  task_plan: { max_steps: number }
  provider_runtime: { max_concurrent_requests: number; request_semaphore_timeout: number; max_retries: number }
  web: { max_concurrent_chats: number; max_pending_chats: number; pending_chat_timeout: number }
  message: { max_workers: number; max_queued_messages: number }
  cron: { poll_interval: number; history_retention_days: number; session_idle_close_seconds: number; avoid_congestion: boolean; congestion_threshold_ratio: number }
  agent_runtime: { default_timeout: number; queue_maxsize: number }
}

export interface SaveRequest {
  label: string
  userChanges?: Record<string, unknown>
  globalChanges?: Record<string, unknown>
  providerDiscovery?: ProviderType
}

export const settingsTabs: Array<{ id: SettingsTab; label: string; icon: string }> = [
  { id: 'appearance', label: '外观与主题', icon: 'palette' },
  { id: 'provider', label: '模型与 Provider', icon: 'cpu' },
  { id: 'users', label: '用户切换', icon: 'users' },
  { id: 'memory', label: '记忆与上下文', icon: 'archive' },
  { id: 'permissions', label: '权限边界', icon: 'shieldCheck' },
  { id: 'runtime', label: '运行限制', icon: 'sliders' },
  { id: 'advanced', label: '高级配置', icon: 'wrench' },
  { id: 'version', label: '版本查看', icon: 'package' },
  { id: 'about', label: '关于 Kemo', icon: 'info' },
  { id: 'licenses', label: '开源许可', icon: 'knowledge' },
  { id: 'developer', label: '开发者介绍', icon: 'profile' },
]

const settingsTabIds = new Set<SettingsTab>(settingsTabs.map((item) => item.id))

export const multimodalFields: Array<{ key: MultimodalKey; label: string; description: string }> = [
  { key: 'vision', label: '图片识别', description: '图片分析、OCR 与视觉理解模型' },
  { key: 'image_generation', label: '图片生成', description: '文本生成图片的专用模型' },
  { key: 'image_edit', label: '图片编辑', description: '图片修改、局部重绘与图生图模型' },
  { key: 'audio_transcription', label: '语音识别', description: '音频转写与语音转文字模型' },
  { key: 'speech_generation', label: '语音生成', description: '文本转语音模型' },
  { key: 'speech_to_speech', label: '语音生语音', description: '语音到语音的转换模型' },
  { key: 'video_understanding', label: '视频理解', description: '视频分析、时间轴摘要与内容理解模型' },
  { key: 'video_generation', label: '视频生成', description: '文本或素材生成视频的模型' },
  { key: 'file_understanding', label: '文件理解', description: '仅 Kemo：文档理解、摘要与问答；实际格式以模型支持为准' },
]

export const agentModelFields: Array<{ key: AgentModelProfile; label: string; description: string }> = [
  { key: 'default', label: '默认子智能体模型', description: '普通用户子智能体和未指定档位的后台代理；留空时继承主对话模型' },
  { key: 'cheap', label: '轻量子智能体模型', description: '历史标题和记忆提取等轻量后台任务；留空时继承主对话模型' },
  { key: 'reasoning', label: '推理子智能体模型', description: '任务计划、自我改进和需要较深分析的后台任务；留空时继承主对话模型' },
]

export function isSettingsTab(value: string | null): value is SettingsTab {
  return value !== null && settingsTabIds.has(value as SettingsTab)
}

export function record(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
}

function stringValue(value: unknown, fallback = '') {
  return typeof value === 'string' ? value : fallback
}

function numberValue(value: unknown, fallback: number) {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback
}

function booleanValue(value: unknown, fallback: boolean) {
  return typeof value === 'boolean' ? value : fallback
}

export function versionLabel(value: string) {
  const normalized = String(value || '').trim().replace(/^v/i, '')
  return normalized ? `v${normalized}` : tr('未声明')
}

export function versionCheckTime(value: string) {
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return value || tr('未知')
  return parsed.toLocaleString(useUiStore.getState().language, { hour12: false })
}

export function reasoningPolicyDescription(response: KemoModelCapabilitiesResponse | undefined) {
  if (!response) return ''
  const policy = response.capabilities.extensions.reasoning_policy
  const mode = policy?.mode
  const details = mode === 'native'
    ? '网关声明为厂商原生档位'
    : mode === 'mapped'
      ? 'Kemo 逻辑档位由网关映射到厂商档位'
      : mode === 'provider_default'
        ? '网关将使用厂商默认推理策略'
        : '档位由 Kemo 网关能力声明提供'
  return policy?.collapsed
    ? `${details}；部分档位会映射到相同的上游强度`
    : details
}

function stringList(value: unknown) {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : []
}

export function buildUserDraft(config: Record<string, unknown>, defaults: Record<string, unknown> = {}): UserConfigDraft {
  const memory = record(config.memory)
  const memoryLimits = { ...record(record(defaults.memory).temporary_injection_limits), ...record(memory.temporary_injection_limits) }
  const provider = record(config.provider)
  const providerType: ProviderType = provider.type === 'kemo' ? 'kemo' : 'chat'
  const agentModels = record(config.agent_models)
  const multimodal = record(config.multimodal_models)
  const multimodalRouting = record(config.multimodal_routing)
  const knowledge = record(config.knowledge)
  const skills = record(config.skills)
  const expand = record(config.expand)
  const perception = record(config.perception)
  const plugins = record(config.plugins)
  const taskPlan = record(config.task_plan)
  return {
    provider: {
      type: providerType,
      model: stringValue(provider.model),
      base_url: stringValue(provider.base_url),
      api_key: stringValue(provider.api_key),
      api_key_env: stringValue(provider.api_key_env),
      stream: booleanValue(provider.stream, true),
      reasoning_effort: providerType === 'kemo'
        ? normalizeKemoReasoningEffort(provider.reasoning_effort)
        : normalizeReasoningEffort(provider.reasoning_effort),
      supports_image_input: stringList(provider.input_modalities).includes('image'),
      supports_audio_input: stringList(provider.input_modalities).includes('audio'),
      supports_video_input: stringList(provider.input_modalities).includes('video'),
      supports_file_input: stringList(provider.input_modalities).includes('file'),
    },
    agent_models: {
      default: stringValue(agentModels.default),
      cheap: stringValue(agentModels.cheap),
      reasoning: stringValue(agentModels.reasoning),
    },
    multimodal_models: {
      vision: stringValue(multimodal.vision),
      image_generation: stringValue(multimodal.image_generation),
      image_edit: stringValue(multimodal.image_edit),
      audio_transcription: stringValue(multimodal.audio_transcription),
      speech_generation: stringValue(multimodal.speech_generation),
      speech_to_speech: stringValue(multimodal.speech_to_speech),
      video_understanding: stringValue(multimodal.video_understanding),
      video_generation: stringValue(multimodal.video_generation),
      file_understanding: stringValue(multimodal.file_understanding),
    },
    multimodal_routing: {
      vision: ['main', 'dedicated'].includes(stringValue(multimodalRouting.vision))
        ? stringValue(multimodalRouting.vision) as VisionRoutingMode
        : 'auto',
    },
    memory: {
      profile: stringValue(memory.profile) || undefined,
      portrait_sources: Array.isArray(memory.portrait_sources)
        ? memory.portrait_sources.filter((t): t is string => typeof t === 'string')
        : ['seven_days', 'one_month', 'half_year'],
      tiered_prompt_injection: booleanValue(memory.tiered_prompt_injection, true),
      important_prompt_injection: booleanValue(memory.important_prompt_injection, true),
      temporary_injection_limits: {
        seven_days: numberValue(memoryLimits.seven_days, 100),
        one_month: numberValue(memoryLimits.one_month, 200),
        half_year: numberValue(memoryLimits.half_year, 300),
      },
    },
    knowledge: {
      use_shared: booleanValue(knowledge.use_shared, true),
      use_global: booleanValue(knowledge.use_global, true),
    },
    skills: { shared_whitelist: stringList(skills.shared_whitelist) },
    expand: {
      shared_whitelist: stringList(expand.shared_whitelist),
      global_whitelist: stringList(expand.global_whitelist),
      prompt_injection: booleanValue(expand.prompt_injection, true),
    },
    perception: {
      global_whitelist: stringList(perception.global_whitelist),
      prompt_injection: booleanValue(perception.prompt_injection, true),
    },
    plugins: {
      whitelist: stringList(plugins.whitelist),
      permissions: Array.isArray(plugins.permissions)
        ? stringList(plugins.permissions)
        : ['read', 'write', 'delete', 'external'],
    },
    task_plan: {
      auto_accept: booleanValue(taskPlan.auto_accept, false),
      auto_accept_on_timeout: booleanValue(taskPlan.auto_accept_on_timeout, false),
    },
    interactive_decisions: { enabled: booleanValue(record(config.interactive_decisions).enabled, false) },
  }
}

export function buildGlobalDraft(config: Record<string, unknown>): GlobalConfigDraft {
  const agents = record(config.agents)
  const softLimit = numberValue(agents.max_active_context_tokens, 384_000)
  const mode = agents.context_compression_mode
  const memory = record(config.memory)
  const tools = record(config.tools)
  const history = record(config.history)
  const taskPlan = record(config.task_plan)
  const providerRuntime = record(config.provider_runtime)
  const web = record(config.web)
  const message = record(config.message)
  const cron = record(config.cron)
  const agentRuntime = record(config.agent_runtime)
  return {
    agents: {
      token_limit: numberValue(agents.token_limit, 1_000_000),
      context_compression_mode: mode === 'auto' ? 'auto' : mode === 'fixed_ratio' || softLimit === 0 ? 'fixed_ratio' : 'soft_limit',
      max_active_context_tokens: softLimit,
      token_compression_ratio: numberValue(agents.token_compression_ratio, 0.3),
      output_reserve: numberValue(agents.output_reserve, 8192),
    },
    memory: {
      prompt_injection: booleanValue(memory.prompt_injection, true),
    },
    tools: {
      timeout: numberValue(tools.timeout, 240),
      consecutive_identical_call_limit: numberValue(tools.consecutive_identical_call_limit, 8),
      invalid_tool_arguments_retries: numberValue(tools.invalid_tool_arguments_retries, 4),
    },
    history: { consecutive_tool_fail_limit: numberValue(history.consecutive_tool_fail_limit, 5) },
    task_plan: { max_steps: numberValue(taskPlan.max_steps, 20) },
    provider_runtime: {
      max_concurrent_requests: numberValue(providerRuntime.max_concurrent_requests, 10),
      request_semaphore_timeout: numberValue(providerRuntime.request_semaphore_timeout, 300),
      max_retries: numberValue(providerRuntime.max_retries, 3),
    },
    web: {
      max_concurrent_chats: numberValue(web.max_concurrent_chats, 3),
      max_pending_chats: numberValue(web.max_pending_chats, 5),
      pending_chat_timeout: numberValue(web.pending_chat_timeout, 30),
    },
    message: {
      max_workers: numberValue(message.max_workers, 8),
      max_queued_messages: numberValue(message.max_queued_messages, 20),
    },
    cron: {
      history_retention_days: numberValue(cron.history_retention_days, 7),
      session_idle_close_seconds: numberValue(cron.session_idle_close_seconds, 5400),
      poll_interval: numberValue(cron.poll_interval, 30),
      avoid_congestion: booleanValue(cron.avoid_congestion, true),
      congestion_threshold_ratio: numberValue(cron.congestion_threshold_ratio, 0.2),
    },
    agent_runtime: {
      default_timeout: numberValue(agentRuntime.default_timeout, 1800),
      queue_maxsize: numberValue(agentRuntime.queue_maxsize, 50),
    },
  }
}

export function SettingRow({ title, description, control, source }: { title: string; description: string; control: ReactNode; source?: 'user' | 'global' }) {
  useLanguage()
  return <div className="setting-row"><span className="setting-copy"><strong>{tr(title)}{source ? <i className={`config-source ${source}`}>{source === 'user' ? tr('用户') : tr('全局')}</i> : null}</strong><span>{tr(description)}</span></span><span className="setting-control">{control}</span></div>
}

export function Toggle({ checked, label, disabled = false, onChange }: { checked: boolean; label: string; disabled?: boolean; onChange: (value: boolean) => void }) {
  useLanguage()
  return <button type="button" role="switch" aria-label={tr(label)} aria-checked={checked} disabled={disabled} className={`switch ${checked ? 'is-on' : ''}`} onClick={() => onChange(!checked)}>
    <span className="sr-only">{checked ? tr('已开启') : tr('已关闭')}</span>
  </button>
}

export function ProviderSelect({ value, onChange }: { value: ProviderType; onChange: (value: ProviderType) => void }) {
  useLanguage()
  const [open, setOpen] = useState(false)
  const rootRef = useRef<HTMLDivElement>(null)
  const popoverRef = useRef<HTMLDivElement>(null)
  const position = useAnchoredPopover(open, rootRef, { minWidth: 260, maxHeight: 360 })
  const popup = usePopoverMotion(open, position.top === 'auto' ? 'bottom-center' : 'top-center', popoverRef)
  const options: Array<{ value: ProviderType; label: string; description: string }> = [
    { value: 'chat', label: 'chat', description: '兼容 /v1/chat/completions' },
    { value: 'kemo', label: 'kemo', description: '完整 Kemo Provider 协议' },
  ]

  useEffect(() => {
    const closeOnPointerDown = (event: PointerEvent) => {
      if (!rootRef.current?.contains(event.target as Node)
        && !popoverRef.current?.contains(event.target as Node)) setOpen(false)
    }
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('pointerdown', closeOnPointerDown)
    document.addEventListener('keydown', closeOnEscape)
    return () => {
      document.removeEventListener('pointerdown', closeOnPointerDown)
      document.removeEventListener('keydown', closeOnEscape)
    }
  }, [])

  return <div className="config-select-wrap" ref={rootRef}>
    <button
      type="button"
      className={`config-select-trigger ${open ? 'open' : ''}`}
      role="combobox"
      aria-label="Provider 类型"
      aria-controls="provider-type-options"
      aria-expanded={open}
      aria-haspopup="listbox"
      onClick={() => setOpen((current) => !current)}
    >
      <span><strong>{value}</strong><small>{value === 'chat' ? 'OpenAI Chat 兼容' : 'Kemo 原生协议'}</small></span><KemoIcon name="chevronDown" size={16} />
    </button>
    {popup && createPortal(<div {...popup} style={{ ...position, zIndex: 85 }} className="config-select-popover" id="provider-type-options" role="listbox" aria-label={tr('Provider 类型选项')}>
      {options.map((option) => <button
        type="button"
        role="option"
        aria-selected={value === option.value}
        className={value === option.value ? 'active' : ''}
        key={option.value}
        onClick={() => { onChange(option.value); setOpen(false) }}
      >
        <span><strong>{option.label}</strong><small>{option.description}</small></span>
        {value === option.value ? <KemoIcon name="check" size={16} className="ki-on-show" /> : <i aria-hidden="true" />}
      </button>)}
    </div>, document.body)}
  </div>
}

const visionRoutingOptions: Array<{ value: VisionRoutingMode; label: string; description: string }> = [
  { value: 'auto', label: '自动 — 主模型优先', description: '主模型支持图片时直接使用，否则切换专用视觉模型' },
  { value: 'main', label: '仅主模型', description: '始终交给主模型处理；需要确认主模型支持图片输入' },
  { value: 'dedicated', label: '仅专用视觉模型', description: '始终使用“图片识别”中配置的专用视觉模型' },
]

export function VisionRoutingSelect({ value, onChange }: { value: VisionRoutingMode; onChange: (value: VisionRoutingMode) => void }) {
  useLanguage()
  const [open, setOpen] = useState(false)
  const rootRef = useRef<HTMLDivElement>(null)
  const popoverRef = useRef<HTMLDivElement>(null)
  const position = useAnchoredPopover(open, rootRef, { minWidth: 260, maxHeight: 360 })
  const popup = usePopoverMotion(open, position.top === 'auto' ? 'bottom-center' : 'top-center', popoverRef)
  const listboxId = useId()
  const selected = visionRoutingOptions.find((option) => option.value === value) ?? visionRoutingOptions[0]

  useEffect(() => {
    if (!open) return
    const closeOnPointerDown = (event: PointerEvent) => {
      if (!rootRef.current?.contains(event.target as Node)
        && !popoverRef.current?.contains(event.target as Node)) setOpen(false)
    }
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('pointerdown', closeOnPointerDown)
    document.addEventListener('keydown', closeOnEscape)
    return () => {
      document.removeEventListener('pointerdown', closeOnPointerDown)
      document.removeEventListener('keydown', closeOnEscape)
    }
  }, [open])

  return <div className={`config-select-wrap vision-routing-select ${open ? 'open' : ''}`} ref={rootRef}>
    <button
      type="button"
      className={`config-select-trigger ${open ? 'open' : ''}`}
      role="combobox"
      aria-label="图片路由"
      aria-controls={listboxId}
      aria-expanded={open}
      aria-haspopup="listbox"
      onClick={() => setOpen((current) => !current)}
      onKeyDown={(event) => {
        if (!open && ['ArrowDown', 'ArrowUp'].includes(event.key)) {
          event.preventDefault()
          setOpen(true)
        }
      }}
    >
      <span><strong>{selected.label}</strong><small>{selected.description}</small></span><KemoIcon name="chevronDown" size={16} />
    </button>
    {popup ? createPortal(<div {...popup} style={{ ...position, zIndex: 85 }} className="config-select-popover vision-routing-popover" id={listboxId} role="listbox" aria-label={tr('图片路由选项')}>
      {visionRoutingOptions.map((option) => <button
        type="button"
        role="option"
        aria-selected={value === option.value}
        className={value === option.value ? 'active' : ''}
        key={option.value}
        onClick={() => {
          onChange(option.value)
          setOpen(false)
        }}
      >
        <span><strong>{option.label}</strong><small>{option.description}</small></span>
        {value === option.value ? <KemoIcon name="check" size={16} className="ki-on-show" /> : <i aria-hidden="true" />}
      </button>)}
    </div>, document.body) : null}
  </div>
}

export { ModelSelectField } from './SettingsModelSelect'

export function NumberInput({ label, value, min = 0, max, step = 1, onChange, disabled }: { disabled?: boolean; label: string; value: number; min?: number; max?: number; step?: number; onChange: (value: number) => void }) {
  useLanguage()
  return <input className="config-field config-number" type="number" disabled={disabled} aria-label={label} value={value} min={min} max={max} step={step} onChange={(event) => onChange(Number(event.target.value))} />
}

export function TagInput({ label, value, onChange }: { label: string; value: string[]; onChange: (value: string[]) => void }) {
  useLanguage()
  const [draft, setDraft] = useState('')
  const commit = () => {
    const additions = draft.split(/[,，\n]/).map((item) => item.trim()).filter(Boolean)
    if (additions.length) onChange(Array.from(new Set([...value, ...additions])))
    setDraft('')
  }
  return <div className="config-tag-input" role="group" aria-label={label}>
    {value.map((item) => <span className="config-tag" key={item}>{item}<button type="button" aria-label={`移除 ${item}`} onClick={() => onChange(value.filter((entry) => entry !== item))}><KemoIcon name="close" size={12} className="config-tag-remove" /></button></span>)}
    <input
      aria-label={`${label}输入`}
      value={draft}
      placeholder={value.length ? '继续添加…' : '留空表示全部允许'}
      onChange={(event) => setDraft(event.target.value)}
      onBlur={commit}
      onKeyDown={(event) => {
        if (event.key === 'Enter' || event.key === ',' || event.key === '，') {
          event.preventDefault()
          commit()
        } else if (event.key === 'Backspace' && !draft && value.length) {
          onChange(value.slice(0, -1))
        }
      }}
    />
  </div>
}

export function ConfigSaveBar({ label, description, pending, saved, onSave }: { label: string; description: string; pending: boolean; saved: boolean; onSave: () => Promise<boolean> | void }) {
  useLanguage()
  const localizedLabel = tr(label)
  const savedLabel = label.replace(/^保存/, '') + ' 已保存'
  return <div className="settings-savebar">
    <span><strong>{saved ? tr(savedLabel) : localizedLabel}</strong><small>{tr(description)}</small></span>
    <SaveButton key={label} label={localizedLabel} disabled={pending} onSave={onSave} />
  </div>
}
