import { t as tr, useLanguage } from '../i18n'
import { useEffect, useRef, useState } from 'react'
import { useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useOutletContext, useSearchParams } from 'react-router-dom'
import {
  ApiError,
  deleteCompletionSound,
  deleteFailureSound,
  getCompletionSoundStatus,
  getFailureSoundStatus,
  getGlobalConfig,
  getChatProviderModels,
  getKemoModelCapabilities,
  getKemoProviderModels,
  getSettings,
  getUserConfig,
  getVersion,
  getVersionCheck,
  patchGlobalConfig,
  patchPreferences,
  restartSystem,
  uploadCompletionSound,
  uploadFailureSound,
} from '../api/client'
import type { ShellOutletContext } from '../components/AppShell'
import type { KemoModelCapabilitiesResponse } from '../types/api'
import { ReasoningEffortSelect } from '../components/ReasoningEffortSelect'
import {
  normalizeKemoReasoningEffort,
  normalizeReasoningEffort,
  reasoningEffortOptionsFor,
  selectReasoningEffort,
  type ReasoningEffort,
} from '../reasoningEffort'
import { formatBytes, formatDateTime, ModuleError, ModuleFrame, RefreshActionButton, StatusChip } from '../components/ModuleUi'
import { useUiStore } from '../store/ui'
import { copyText } from '../utils/clipboard'
import { playUserCompletionSound, playUserFailureSound } from '../utils/completionSound'
import { isWindowsDesktop } from '../utils/platform'
import { KemoIcon, ReferenceIcon } from '../components/KemoIcon'
import { scheduleRestartReturn } from './restartReturn'
import { SystemRestartConfirmation } from '../components/SystemRestartConfirmation'
import { LanguageSetting } from './LanguageSetting'
import { BackgroundSetting } from './BackgroundSetting'
import { AdvancedSettings } from './AdvancedSettings'
import { SettingsSearch } from './SettingsSearch'
import { ContextCompressionSettings } from './ContextCompressionSettings'
import { AboutSettings } from './AboutSettings'
import { LicensesSettings } from './LicensesSettings'
import { DeveloperSettings } from './DeveloperSettings'
import { providerSaveFilter, saveUserConfig } from '../providerConfigSave'

import {
  SettingsTab,
  ProviderType,
  VisionRoutingMode,
  MultimodalKey,
  AgentModelProfile,
  RestartState,
  UserConfigDraft,
  GlobalConfigDraft,
  SaveRequest,
  MAX_TOOL_ARGUMENT_RETRIES,
  settingsTabs,
  multimodalFields,
  agentModelFields,
  isSettingsTab,
  record,
  versionLabel,
  versionCheckTime,
  reasoningPolicyDescription,
  buildUserDraft,
  buildGlobalDraft,
  SettingRow,
  Toggle,
  ProviderSelect,
  VisionRoutingSelect,
  ModelSelectField,
  NumberInput,
  TagInput,
  ConfigSaveBar,
  SettingsModelOption,
} from './settingsSupport'

type SaveScope = 'user' | 'global'
type WriteReceipt = { status: 'pending' | 'saved' } | { status: 'failed'; message: string }

function acceptDraftSections<T extends object>(current: T | null, submitted: T | null, saved: T, changes: Record<string, unknown>) {
  if (!current || !submitted) return current
  const next = { ...current }
  for (const key of Object.keys(changes) as Array<keyof T>) {
    if (key in saved && current[key] === submitted[key]) next[key] = saved[key]
  }
  return next
}

export function SettingsPage() {
  const { user } = useOutletContext<ShellOutletContext>()
  return <SettingsForm key={user} />
}

function SettingsForm() {
  useLanguage()
  const { user, sessionId, chatRunning, chatRunId, persistedRunStatus, overview } = useOutletContext<ShellOutletContext>()
  const client = useQueryClient()
  const [searchParams, setSearchParams] = useSearchParams()
  const ui = useUiStore()
  const windowsDesktop = isWindowsDesktop()
  const requestedTab = searchParams.get('tab')
  const [tab, setTab] = useState<SettingsTab>(() => isSettingsTab(requestedTab) ? requestedTab : 'appearance')
  const contentRef = useRef<HTMLDivElement>(null)
  const infoTab = tab === 'about' || tab === 'licenses' || tab === 'developer'
  const configEnabled = Boolean(user) && !infoTab
  const providerConfigSaving = useIsMutating(providerSaveFilter(user)) > 0
  const includeStorageStatus = tab === 'version'
  const settingsQuery = useQuery({
    queryKey: includeStorageStatus ? ['settings', user, 'storage-status'] : ['settings', user],
    queryFn: ({ signal }) => getSettings(user, signal, includeStorageStatus), enabled: configEnabled,
  })
  const schemaVersions = settingsQuery.data?.schema_versions
  const memoryStorage = settingsQuery.data?.memory_storage
  const userConfigQuery = useQuery({ queryKey: ['user-config', user], queryFn: ({ signal }) => getUserConfig(user, signal), enabled: configEnabled && !providerConfigSaving })
  const globalConfigQuery = useQuery({ queryKey: ['global-config'], queryFn: ({ signal }) => getGlobalConfig(signal), enabled: configEnabled })
  const storedProviderType = record(userConfigQuery.data?.config.provider).type === 'kemo' ? 'kemo' : 'chat'
  const providerModelsQuery = useQuery({
    queryKey: ['provider-models', user, storedProviderType],
    queryFn: async ({ signal }): Promise<SettingsModelOption[]> => {
      if (storedProviderType === 'chat') {
        const response = await getChatProviderModels(user, signal)
        return response.data.map((item) => ({
          id: item.id,
          provider_id: item.owned_by || 'chat',
          provider_model: item.id,
          source: 'chat' as const,
        }))
      }
      const response = await getKemoProviderModels(user, undefined, signal)
      return response.data
        .filter((item) => item.task === 'llm' || item.task === 'unknown')
        .map((item) => ({
          id: item.id,
          provider_id: item.provider_id,
          provider_model: item.provider_model,
          task: item.task,
          source: 'kemo' as const,
        }))
    },
    enabled: Boolean(user) && Boolean(userConfigQuery.data) && tab === 'provider',
    staleTime: 300_000,
    retry: false,
  })
  const versionQuery = useQuery({ queryKey: ['version'], queryFn: ({ signal }) => getVersion(signal) })
  const versionCheckQuery = useQuery({
    queryKey: ['version-check'],
    queryFn: ({ signal }) => getVersionCheck(undefined, signal),
    enabled: tab === 'version',
    staleTime: 180_000,
  })
  const completionSoundQuery = useQuery({
    queryKey: ['completion-sound', user],
    queryFn: ({ signal }) => getCompletionSoundStatus(user, signal),
    enabled: Boolean(user) && windowsDesktop && tab === 'appearance',
    retry: false,
  })
  const failureSoundQuery = useQuery({
    queryKey: ['failure-sound', user],
    queryFn: ({ signal }) => getFailureSoundStatus(user, signal),
    enabled: Boolean(user) && windowsDesktop && tab === 'appearance',
    retry: false,
  })
  const [userDraft, setUserDraft] = useState<UserConfigDraft | null>(null)
  const [globalDraft, setGlobalDraft] = useState<GlobalConfigDraft | null>(null)
  const providerModels = providerModelsQuery.isError ? [] : providerModelsQuery.data ?? []
  const [formError, setFormError] = useState('')
  const [savedLabel, setSavedLabel] = useState('')
  const [receipts, setReceipts] = useState<Partial<Record<SaveScope, WriteReceipt>>>({})
  const savePending = Object.values(receipts).some(receipt => receipt.status === 'pending')
  const stagedSave = useRef<{ request: SaveRequest; submittedUser: UserConfigDraft | null; submittedGlobal: GlobalConfigDraft | null } | null>(null)
  const [restartState, setRestartState] = useState<RestartState>('idle')
  const [restartMessage, setRestartMessage] = useState('')
  const [restartCanForce, setRestartCanForce] = useState(false)
  const [versionCopyState, setVersionCopyState] = useState<'idle' | 'copied' | 'failed'>('idle')
  const [completionSoundFeedback, setCompletionSoundFeedback] = useState('')
  const [completionSoundPreviewing, setCompletionSoundPreviewing] = useState(false)
  const [failureSoundFeedback, setFailureSoundFeedback] = useState('')
  const [failureSoundPreviewing, setFailureSoundPreviewing] = useState(false)
  const restartCleanupRef = useRef<(() => void) | null>(null)
  const completionSoundInputRef = useRef<HTMLInputElement | null>(null)
  const failureSoundInputRef = useRef<HTMLInputElement | null>(null)
  const selectedProviderModel = userDraft?.provider.model.trim() || ''
  const selectedCatalogModel = providerModels.find((item) => item.id === selectedProviderModel)
  const providerCapabilitiesEnabled = Boolean(
    user
      && tab === 'provider'
      && storedProviderType === 'kemo'
      && userDraft?.provider.type === 'kemo'
      && providerModelsQuery.isSuccess
      && !providerConfigSaving
      && selectedProviderModel,
  )
  const providerCapabilitiesQuery = useQuery({
    queryKey: ['provider-model-capabilities', user, selectedProviderModel, record(userConfigQuery.data?.config.provider).base_url || ''],
    queryFn: ({ signal }) => getKemoModelCapabilities(user, selectedProviderModel, undefined, signal),
    enabled: providerCapabilitiesEnabled,
    staleTime: 300_000,
    retry: false,
  })

  const versionCheckMutation = useMutation({
    mutationFn: () => getVersionCheck(true),
    onSuccess: (data) => client.setQueryData(['version-check'], data),
  })
  const completionSoundUploadMutation = useMutation({
    mutationFn: (file: File) => uploadCompletionSound(user, file),
    onSuccess: (response) => {
      client.setQueryData(['completion-sound', user], response.status)
      setCompletionSoundFeedback('结束音效已保存。')
    },
    onError: (error) => setCompletionSoundFeedback(error instanceof Error ? error.message : '结束音效上传失败'),
  })
  const completionSoundDeleteMutation = useMutation({
    mutationFn: () => deleteCompletionSound(user),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['completion-sound', user] })
      setCompletionSoundFeedback('结束音效已清除。')
    },
    onError: (error) => setCompletionSoundFeedback(error instanceof Error ? error.message : '结束音效清除失败'),
  })
  const failureSoundUploadMutation = useMutation({
    mutationFn: (file: File) => uploadFailureSound(user, file),
    onSuccess: (response) => {
      client.setQueryData(['failure-sound', user], response.status)
      setFailureSoundFeedback('失败音效已保存。')
    },
    onError: (error) => setFailureSoundFeedback(error instanceof Error ? error.message : '失败音效上传失败'),
  })
  const failureSoundDeleteMutation = useMutation({
    mutationFn: () => deleteFailureSound(user),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['failure-sound', user] })
      setFailureSoundFeedback('失败音效已清除。')
    },
    onError: (error) => setFailureSoundFeedback(error instanceof Error ? error.message : '失败音效清除失败'),
  })

  useEffect(() => () => {
    restartCleanupRef.current?.()
  }, [])

  useEffect(() => {
    const userConfig = userConfigQuery.data?.config
    const globalConfig = globalConfigQuery.data?.config
    if (userConfig && globalConfig) setUserDraft(current => current ?? buildUserDraft(userConfig, globalConfig))
  }, [userConfigQuery.data, globalConfigQuery.data])

  useEffect(() => {
    setCompletionSoundFeedback('')
    setCompletionSoundPreviewing(false)
    setFailureSoundFeedback('')
    setFailureSoundPreviewing(false)
  }, [user, tab])

  useEffect(() => {
    const config = globalConfigQuery.data?.config
    if (config) setGlobalDraft(current => current ?? buildGlobalDraft(config))
  }, [globalConfigQuery.data])

  useEffect(() => {
    const capabilities = providerCapabilitiesQuery.data?.capabilities
    if (!capabilities?.reasoning.supported || !capabilities.reasoning.efforts.length) return
    const fallback = selectReasoningEffort(
      userDraft?.provider.reasoning_effort,
      capabilities.reasoning.efforts,
    )
    if (!fallback || fallback === userDraft?.provider.reasoning_effort) return
    setUserDraft((current) => {
      if (
        !current
        || current.provider.type !== 'kemo'
        || current.provider.model.trim() !== capabilities.model
      ) return current
      return {
        ...current,
        provider: { ...current.provider, reasoning_effort: fallback },
      }
    })
  }, [providerCapabilitiesQuery.data, userDraft?.provider.reasoning_effort])

  useEffect(() => {
    if (isSettingsTab(requestedTab)) setTab(requestedTab)
  }, [requestedTab])

  const saveMutation = useMutation({
    mutationKey: ['provider-config', user, 'settings'],
    mutationFn: async (_providerWrite: boolean) => {
      // Mutation variables hold only the Provider-write flag, not the password.
      const { request, submittedUser, submittedGlobal } = stagedSave.current!
      stagedSave.current = null
      const { userChanges, globalChanges, providerDiscovery } = request
      const write = async (scope: SaveScope, run: () => Promise<void>) => {
        try {
          await run()
          setReceipts(current => ({ ...current, [scope]: { status: 'saved' } }))
          return true
        } catch (error) {
          setReceipts(current => ({ ...current, [scope]: { status: 'failed', message: error instanceof Error ? error.message : String(error) } }))
          return false
        }
      }
      const results = await Promise.all([
        userChanges && write('user', async () => {
          const receipt = await saveUserConfig(client, user, userChanges)
          const saved = buildUserDraft(receipt.config, globalConfigQuery.data?.config)
          setUserDraft(current => {
            const next = acceptDraftSections(current, submittedUser, saved, userChanges)
            if (next && userChanges.provider && current?.provider.api_key === submittedUser?.provider.api_key) {
              return { ...next, provider: { ...next.provider, api_key: saved.provider.api_key } }
            }
            return next
          })
        }),
        globalChanges && write('global', async () => {
          const receipt = await patchGlobalConfig(globalChanges)
          void client.cancelQueries({ queryKey: ['global-config'] })
          client.setQueryData(['global-config'], receipt)
          setGlobalDraft(current => acceptDraftSections(current, submittedGlobal, buildGlobalDraft(record(receipt.config)), globalChanges))
          void client.invalidateQueries({ queryKey: ['settings', user] })
          void client.invalidateQueries({ queryKey: ['overview', user] })
          void client.invalidateQueries({ queryKey: ['runtime-status', user] })
        }),
      ])
      if (results.every(result => result !== false)) setSavedLabel(request.label)
      if (results[0] === true && providerDiscovery) {
        void client.resetQueries({ queryKey: ['provider-model-capabilities', user] })
        void client.resetQueries({ queryKey: ['composer-provider-models', user] })
        void client.resetQueries({ queryKey: ['provider-models', user, providerDiscovery], exact: true })
      }
    },
  })

  const switchTab = (nextTab: SettingsTab) => {
    setTab(nextTab)
    setFormError('')
  }

  const switchUser = (nextUser: string) => {
    if (chatRunning || nextUser === user) return
    const next = new URLSearchParams(searchParams)
    next.set('user', nextUser)
    next.delete('session')
    next.set('tab', 'users')
    setSearchParams(next)
  }

  const saveAppearance = (changes: { theme?: 'light' | 'dark'; font_size?: 'small' | 'medium' | 'large' }) => {
    void patchPreferences(user, changes)
  }

  const chooseCompletionSound = (file: File | undefined) => {
    if (!file) return
    setCompletionSoundFeedback('')
    completionSoundUploadMutation.mutate(file)
  }

  const previewCompletionSound = async () => {
    if (completionSoundPreviewing || !completionSoundQuery.data?.available) return
    setCompletionSoundFeedback('')
    setCompletionSoundPreviewing(true)
    try {
      const played = await playUserCompletionSound(user)
      setCompletionSoundFeedback(played ? '正在试听结束音效。' : '无法播放结束音效；请检查浏览器播放权限。')
    } finally {
      setCompletionSoundPreviewing(false)
    }
  }

  const chooseFailureSound = (file: File | undefined) => {
    if (!file) return
    setFailureSoundFeedback('')
    failureSoundUploadMutation.mutate(file)
  }

  const previewFailureSound = async () => {
    if (failureSoundPreviewing || !failureSoundQuery.data?.available) return
    setFailureSoundFeedback('')
    setFailureSoundPreviewing(true)
    try {
      const played = await playUserFailureSound(user)
      setFailureSoundFeedback(played ? '正在试听失败音效。' : '无法播放失败音效；请检查浏览器播放权限。')
    } finally {
      setFailureSoundPreviewing(false)
    }
  }

  const refreshAll = () => {
    if (savePending || providerConfigSaving) return
    setSavedLabel('')
    setFormError('')
    setReceipts({})
    void Promise.all([
      userConfigQuery.refetch(),
      globalConfigQuery.refetch(),
    ]).then(([userResult, globalResult]) => {
      if (userResult.isSuccess && globalResult.isSuccess) setUserDraft(buildUserDraft(userResult.data.config, globalResult.data.config))
      if (globalResult.isSuccess) setGlobalDraft(buildGlobalDraft(globalResult.data.config))
    })
    void Promise.all([
      settingsQuery.refetch(),
      versionQuery.refetch(),
      ...(tab === 'provider' ? [providerModelsQuery.refetch()] : []),
    ])
  }
  const settingsRefreshing = settingsQuery.isFetching || userConfigQuery.isFetching || globalConfigQuery.isFetching || versionQuery.isFetching

  const submit = (request: SaveRequest, validationError = '') => {
    const providerWrite = Boolean(request.userChanges?.provider)
    if (saveMutation.isPending || stagedSave.current || (providerWrite && client.isMutating(providerSaveFilter(user)))) return
    if (validationError) {
      setFormError(validationError)
      return
    }
    setSavedLabel('')
    setFormError('')
    setReceipts({
      ...(request.userChanges && { user: { status: 'pending' } }),
      ...(request.globalChanges && { global: { status: 'pending' } }),
    })
    stagedSave.current = { request, submittedUser: userDraft, submittedGlobal: globalDraft }
    saveMutation.mutate(providerWrite)
  }

  const saveProvider = () => {
    if (!userDraft) return
    let validation = ''
    if (!userDraft.provider.model.trim()) validation = '模型名称不能为空。'
    else if (!userDraft.provider.base_url.trim()) validation = 'Base URL 不能为空。'
    else {
      try {
        const url = new URL(userDraft.provider.base_url)
        if (!['http:', 'https:'].includes(url.protocol)) validation = 'Base URL 只允许 http 或 https。'
      } catch { validation = 'Base URL 格式不正确。' }
    }
    const inputModalities = ['text']
    if (userDraft.provider.supports_image_input) inputModalities.push('image')
    if (userDraft.provider.type === 'kemo') {
      if (userDraft.provider.supports_audio_input) inputModalities.push('audio')
      if (userDraft.provider.supports_video_input) inputModalities.push('video')
      if (userDraft.provider.supports_file_input) inputModalities.push('file')
    }
    const provider: Record<string, unknown> = {
      model: userDraft.provider.model.trim(),
      stream: userDraft.provider.stream,
      reasoning_effort: userDraft.provider.reasoning_effort,
      input_modalities: inputModalities,
    }
    const stored = record(userConfigQuery.data?.config.provider)
    const connection = {
      type: userDraft.provider.type,
      base_url: userDraft.provider.base_url.trim(),
      api_key: userDraft.provider.api_key,
      api_key_env: userDraft.provider.api_key_env,
    }
    const changed = Object.entries(connection).filter(([key, value]) =>
      value !== (stored[key] ?? '') && (key !== 'api_key' || value !== '***'))
    for (const [key, value] of changed) provider[key] = value
    submit({
      label: '保存模型与 Provider',
      providerDiscovery: changed.length ? userDraft.provider.type : undefined,
      userChanges: {
        provider,
        agent_models: userDraft.agent_models,
        multimodal_models: userDraft.multimodal_models,
        multimodal_routing: userDraft.multimodal_routing,
      },
    }, validation)
  }

  const saveMemory = () => {
    if (!globalDraft || !userDraft) return
    const { agents } = globalDraft
    const memoryLimits = userDraft.memory.temporary_injection_limits
    const integers = [agents.token_limit, agents.output_reserve, memoryLimits.seven_days, memoryLimits.one_month, memoryLimits.half_year]
    let validation = integers.every(Number.isInteger) ? '' : 'Token、输出预留和记忆上限必须为整数。'
    if (!validation && agents.token_limit <= 0) validation = 'Token 上限必须大于 0。'
    if (!validation && (!Number.isInteger(agents.max_active_context_tokens) || agents.max_active_context_tokens < 0)) validation = '活跃上下文软上限必须是非负整数。'
    if (!validation && agents.context_compression_mode === 'soft_limit' && agents.max_active_context_tokens === 0) validation = '手动软上限必须大于 0。'
    if (!validation && (agents.token_compression_ratio <= 0 || agents.token_compression_ratio >= 1)) validation = '历史压缩比例必须大于 0 且小于 1。'
    if (!validation && (agents.output_reserve <= 0 || agents.output_reserve >= agents.token_limit)) validation = '输出预留必须大于 0 且小于总 Token 上限。'
    if (!validation && Object.values(memoryLimits).some((value) => value < 0)) validation = '记忆注入上限不能小于 0。'
    submit({
      label: '保存记忆与上下文',
      globalChanges: { agents, memory: globalDraft.memory },
      userChanges: { memory: {
        ...userDraft.memory,
        ...(record(userConfigQuery.data?.config.memory).profile && !userDraft.memory.profile ? { profile: null } : {}),
      } },
    }, validation)
  }

  const savePermissions = () => {
    if (!userDraft) return
    submit({
      label: '保存权限边界',
      userChanges: {
        knowledge: userDraft.knowledge,
        skills: userDraft.skills,
        expand: userDraft.expand,
        perception: userDraft.perception,
        plugins: userDraft.plugins,
      },
    })
  }

  const saveRuntime = () => {
    if (!userDraft || !globalDraft) return
    const positiveIntegers = [globalDraft.tools.timeout, globalDraft.tools.consecutive_identical_call_limit, globalDraft.history.consecutive_tool_fail_limit, globalDraft.task_plan.max_steps, globalDraft.cron.poll_interval, globalDraft.cron.session_idle_close_seconds, globalDraft.agent_runtime.default_timeout, globalDraft.provider_runtime.max_concurrent_requests, globalDraft.provider_runtime.request_semaphore_timeout, globalDraft.web.max_concurrent_chats, globalDraft.web.pending_chat_timeout]
    const nonnegativeIntegers = [globalDraft.web.max_pending_chats, globalDraft.message.max_queued_messages, globalDraft.agent_runtime.queue_maxsize]
    const toolRetries = globalDraft.tools.invalid_tool_arguments_retries
    let validation = positiveIntegers.every((value) => Number.isInteger(value) && value > 0) ? '' : '超时、轮询和并发上限必须为大于 0 的整数。'
    if (!validation && (!Number.isInteger(globalDraft.provider_runtime.max_retries) || globalDraft.provider_runtime.max_retries < 0 || globalDraft.provider_runtime.max_retries > 5)) validation = 'Provider 重试次数必须为 0 到 5 的整数。'
    if (!validation && (!Number.isInteger(toolRetries) || toolRetries < 0 || toolRetries > MAX_TOOL_ARGUMENT_RETRIES)) validation = `工具参数纠错次数必须为 0 到 ${MAX_TOOL_ARGUMENT_RETRIES} 的整数。`
    if (!validation && !nonnegativeIntegers.every((value) => Number.isInteger(value) && value >= 0)) validation = '队列与等待槽上限必须为大于等于 0 的整数。'
    if (!validation && (globalDraft.cron.congestion_threshold_ratio <= 0 || globalDraft.cron.congestion_threshold_ratio > 1)) validation = 'Cron 退避阈值必须大于 0 且不超过 1。'
    if (!validation && (!Number.isInteger(globalDraft.cron.history_retention_days) || globalDraft.cron.history_retention_days < 0 || globalDraft.cron.history_retention_days > 3650)) validation = '定时任务历史保留天数必须是 0 到 3650 的整数；0 表示永久保留。'
    if (!validation && (!Number.isInteger(globalDraft.cron.session_idle_close_seconds) || globalDraft.cron.session_idle_close_seconds < 3600)) validation = '闲置会话兜底阈值必须是至少 3600 秒的整数。'
    submit({
      label: '保存运行限制',
      userChanges: { task_plan: userDraft.task_plan, interactive_decisions: userDraft.interactive_decisions },
      globalChanges: {
        tools: globalDraft.tools,
        history: globalDraft.history,
        task_plan: globalDraft.task_plan,
        cron: globalDraft.cron,
        agent_runtime: globalDraft.agent_runtime,
        provider_runtime: globalDraft.provider_runtime,
        web: globalDraft.web,
        message: globalDraft.message,
      },
    }, validation)
  }

  const confirmRestart = async (force = false) => {
    if ((!force && chatRunning) || restartState === 'restarting' || restartState === 'waiting') return
    const port = Number.parseInt(window.location.port || '80', 10)
    if (!Number.isInteger(port) || port < 1 || port > 65535) {
      setRestartState('failed')
      setRestartMessage('无法从当前网页地址识别有效端口。')
      setRestartCanForce(false)
      return
    }
    setRestartState('restarting')
    setRestartCanForce(false)
    setRestartMessage(`正在请求${force ? '强制' : ''}重启智能体并继续使用端口 ${port}…`)
    try {
      await restartSystem(port, force)
      setRestartMessage(`${force ? '强制重启' : '重启'}请求已提交，正在等待端口 ${port} 恢复…`)
    } catch (error) {
      if (error instanceof ApiError) {
        setRestartState('failed')
        setRestartMessage(error.message)
        setRestartCanForce(!force && error.status === 409 && error.code === 'conflict')
        return
      }
      setRestartMessage('服务连接已中断，正在等待新实例接管当前端口…')
    }
    setRestartState('waiting')
    restartCleanupRef.current?.()
    restartCleanupRef.current = scheduleRestartReturn(user, sessionId, () => {
      setRestartState('failed')
      setRestartMessage('服务尚未恢复。对话空间链接已保留，请稍后重试。')
    })
  }
  const closeRestartConfirmation = () => {
    setRestartState((current) => current === 'confirming-force' ? 'failed' : 'idle')
  }
  const versionCheck = versionCheckQuery.data
  const versionCommands = versionCheck?.managed_install ? undefined : versionCheck?.commands
  const checkOnly = versionCommands && versionCommands.recommended === versionCommands.check
  const versionChecking = versionCheckQuery.isFetching || versionCheckMutation.isPending
  const checkVersionNow = () => {
    setVersionCopyState('idle')
    versionCheckMutation.mutate()
  }
  const copyVersionUpdateCommand = async () => {
    const command = versionCommands?.recommended
    if (!command) return
    try {
      await copyText(command)
      setVersionCopyState('copied')
    } catch {
      setVersionCopyState('failed')
    }
  }
  const modelPickerEnabled = Boolean(userDraft && providerModels.length > 0
    && userDraft.provider.type === storedProviderType && providerModels[0]?.source === storedProviderType)
  const modelPickerDescription = modelPickerEnabled
    ? userDraft?.provider.type === 'chat'
      ? '可直接输入模型名，或从当前 Chat Provider 的 /models 列表中选择'
      : '可直接输入模型名，或从已验证 Kemo 模型目录中选择'
    : '模型列表未加载时仍可直接输入模型名'
  const catalogMessage = providerModelsQuery.isFetching ? tr('正在获取模型列表…')
    : providerModelsQuery.isError ? providerModelsQuery.error.message
      : storedProviderType === 'kemo' && providerModelsQuery.isSuccess
        ? providerModels.length ? `Kemo API 已验证，已获取 ${providerModels.length} 个可用模型`
          : tr('Kemo API 已验证，但当前密钥没有可用的 LLM 模型')
        : ''
  const kemoReasoning = providerCapabilitiesQuery.data?.capabilities.reasoning
  const kemoReasoningOptions = kemoReasoning?.supported
    ? reasoningEffortOptionsFor(kemoReasoning.efforts)
    : []
  const kemoReasoningAvailable = kemoReasoningOptions.length > 0
  const kemoReasoningDescription = providerCapabilitiesQuery.data
    ? kemoReasoningAvailable
      ? `${reasoningPolicyDescription(providerCapabilitiesQuery.data)}${providerCapabilitiesQuery.data.warning ? `；${providerCapabilitiesQuery.data.warning}` : ''}`
      : '当前模型声明不支持推理；运行时不会向 Kemo 网关提交 reasoning 参数'
    : providerCapabilitiesQuery.isPending && providerCapabilitiesEnabled
      ? '正在读取当前模型的 Kemo 思考能力声明'
      : providerCapabilitiesQuery.isError
        ? '能力信息读取失败；为避免提交无效参数，运行时不会假定模型支持固定五档'
        : userDraft?.provider.type === 'kemo'
          ? selectedCatalogModel
            ? '网关未为当前模型提供可用的思考能力声明'
            : '请先选择当前密钥可用的 Kemo 模型；不会套用固定五档'
          : '控制主对话和子智能体的推理深度；不可关闭，缺省使用中度'

  return <div className="page settings-page"><div className="page-inner wide">
    <div className="page-head"><div className="page-head-copy"><h1 className="page-title">{tr("配置")}</h1>
      {!infoTab && <p className="page-desc">{tr('主题、语言与字号仅改变网页界面；其他分类分别保存运行配置。')}</p>}</div>
      <div className="page-head-actions">
        <SettingsSearch tab={tab} onNavigate={switchTab} contentRef={contentRef} windows={windowsDesktop}
          provider={userDraft?.provider.type} compression={globalDraft?.agents.context_compression_mode} />
        {!infoTab && <RefreshActionButton pending={settingsRefreshing} label={tr("重新读取")} pendingLabel={tr("读取中…")} onClick={refreshAll} />}
      </div></div>
    {settingsQuery.data?.authentication?.unrestricted_host && <div className="banner banner-warning" role="alert">
      {tr('Web 主机名检查已关闭（WEB_ALLOWED_HOSTS=*）。来源检查和实例认证仍按当前配置执行。')}</div>}
    {!infoTab && (settingsQuery.isError || userConfigQuery.isError || globalConfigQuery.isError) ? <ModuleError message="配置读取失败，请检查配置文件格式或 Web API。" /> : null}
    {tab === 'version' && versionQuery.isError ? <ModuleError message="版本信息读取失败，请检查 version.json。" /> : null}
    {!infoTab && <>
      {formError ? <ModuleError message={formError} /> : null}
      {receipts.user?.status === 'failed' && <ModuleError message={`${tr('用户配置保存失败')}：${receipts.user.message}`} />}
      {receipts.global?.status === 'failed' && <ModuleError message={`${tr('全局配置保存失败')}：${receipts.global.message}`} />}
      {receipts.global && receipts.user?.status === 'saved' && <div role="status">{tr('用户配置已保存')}</div>}
      {receipts.user && receipts.global?.status === 'saved' && <div role="status">{tr('全局配置已保存')}</div>}
    </>}
    <div className="settings-layout">
      <nav className="settings-nav" aria-label={tr("配置分类")}>
        {settingsTabs.map((item) => <button type="button" key={item.id} aria-current={tab === item.id ? 'page' : undefined} className={`settings-nav-item ${tab === item.id ? 'active is-active' : ''}`} onClick={() => switchTab(item.id)}>
          <ReferenceIcon name={item.icon} /><span>{tr(item.label)}</span></button>)}
      </nav>

      <div className="settings-content" ref={contentRef}>
        {tab === 'appearance' ? <>
          <LanguageSetting key={user} user={user} />
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr("界面主题")}</strong><span>{tr("只影响当前用户的 Web 外观，不修改智能体运行配置。")}</span></div>
            <div className="setting-row theme-setting-row">
              <span className="setting-copy"><strong>{tr("网页主题")}</strong><span>{tr("高级白与高级黑使用相同布局，可随时切换。")}</span></span>
              <div className="theme-choice-group" role="radiogroup" aria-label={tr("界面主题")}>
                <button type="button" className={`theme-choice ${ui.theme === 'light' ? 'active' : ''}`} role="radio" aria-label={tr("高级白")} aria-checked={ui.theme === 'light'} onClick={() => { ui.setTheme('light'); saveAppearance({ theme: 'light' }) }}><span className="theme-preview light" data-theme="light" aria-hidden="true"><span className="tp-side" /><span className="tp-top" /><span className="tp-card" /><span className="tp-line" /></span><span className="theme-choice-copy"><span><strong>{tr("高级白")}</strong><span>{tr("中性白灰 · 清晰轻盈")}</span></span><KemoIcon name="check" className="theme-choice-check" size={14} /></span></button>
                <button type="button" className={`theme-choice ${ui.theme === 'dark' ? 'active' : ''}`} role="radio" aria-label={tr("高级黑")} aria-checked={ui.theme === 'dark'} onClick={() => { ui.setTheme('dark'); saveAppearance({ theme: 'dark' }) }}><span className="theme-preview dark" data-theme="dark" aria-hidden="true"><span className="tp-side" /><span className="tp-top" /><span className="tp-card" /><span className="tp-line" /></span><span className="theme-choice-copy"><span><strong>{tr("高级黑")}</strong><span>{tr("柔和黑灰 · 沉静专注")}</span></span><KemoIcon name="check" className="theme-choice-check" size={14} /></span></button>
              </div>
            </div>
          </article>
          <BackgroundSetting key={`background:${user}`} user={user} />
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr("界面字号")}</strong><span>{tr("文字与顶部栏关键控件同步缩放。")}</span></div>
            <div className="setting-row font-setting-row"><span className="setting-copy"><strong>{tr("全局界面比例")}</strong><span>{tr("小、中、大三级，默认使用“中”；字号会同步调整正文、控件和侧栏。")}</span></span><div className="font-choice-group" role="radiogroup" aria-label={tr("界面字号")}>{(['small', 'medium', 'large'] as const).map((size) => <button key={size} className={ui.fontSize === size ? 'active' : ''} role="radio" aria-checked={ui.fontSize === size} onClick={() => { ui.setFontSize(size); saveAppearance({ font_size: size }) }}><b>{size === 'small' ? tr('小') : size === 'medium' ? tr('中') : tr('大')}</b></button>)}</div></div>
          </article>
          {windowsDesktop ? <article className="setting-section">
            <div className="setting-section-head"><strong>{tr("运行结束音效")}</strong><span>{tr("支持 Windows 桌面网页端；格式：MP3、WAV、Ogg、WebM；运行成功完成或受限结束时自动播放。")}</span></div>
            <div className="setting-row completion-sound-row">
              <span className="setting-copy"><strong>{completionSoundQuery.data?.available ? tr('已启用') : tr('未设置')}</strong><span>{completionSoundQuery.data?.available ? `${completionSoundQuery.data.filename} · ${formatBytes(completionSoundQuery.data.size)} · ${formatDateTime(completionSoundQuery.data.updated_at)}` : tr('支持 MP3、WAV、Ogg 和 WebM 音频。')}</span></span>
              <div className="settings-inline-actions">
                <input
                  ref={completionSoundInputRef}
                  type="file"
                  accept="audio/mpeg,audio/mp3,audio/wav,audio/ogg,audio/webm,.mp3,.wav,.ogg,.webm"
                  aria-label={tr("选择结束音效文件")}
                  style={{ display: 'none' }}
                  onChange={(event) => {
                    chooseCompletionSound(event.target.files?.[0])
                    event.target.value = ''
                  }}
                />
                <button type="button" className="module-btn" disabled={completionSoundUploadMutation.isPending} onClick={() => completionSoundInputRef.current?.click()}><KemoIcon name="upload" size={15} />{completionSoundUploadMutation.isPending ? tr('上传中…') : tr('上传音效')}</button>
                <button type="button" className="module-btn" disabled={!completionSoundQuery.data?.available || completionSoundPreviewing} onClick={() => { void previewCompletionSound() }}><KemoIcon name="play" size={15} />{completionSoundPreviewing ? tr('试听中…') : tr('试听')}</button>
                <button type="button" className="module-btn" disabled={!completionSoundQuery.data?.available || completionSoundDeleteMutation.isPending} onClick={() => completionSoundDeleteMutation.mutate()}><KemoIcon name="trash" size={15} />{tr("清除")}</button>
              </div>
              {completionSoundFeedback ? <div className="settings-inline-feedback completion-sound-feedback" role="status">{completionSoundFeedback}</div> : null}
           </div>
           </article> : null}
           {windowsDesktop ? <article className="setting-section">
             <div className="setting-section-head"><strong>{tr("运行失败音效")}</strong><span>{tr("支持 Windows 桌面网页端；运行最终失败且不是取消、暂停或受限停止时播放。")}</span></div>
             <div className="setting-row completion-sound-row">
               <span className="setting-copy"><strong>{failureSoundQuery.data?.available ? tr('已启用') : tr('未设置')}</strong><span>{failureSoundQuery.data?.available ? `${failureSoundQuery.data.filename} · ${formatBytes(failureSoundQuery.data.size)} · ${formatDateTime(failureSoundQuery.data.updated_at)}` : tr('支持 MP3、WAV、Ogg 和 WebM 音频。')}</span></span>
               <div className="settings-inline-actions">
                 <input
                   ref={failureSoundInputRef}
                   type="file"
                   accept="audio/mpeg,audio/mp3,audio/wav,audio/ogg,audio/webm,.mp3,.wav,.ogg,.webm"
                   aria-label={tr("选择失败音效文件")}
                   style={{ display: 'none' }}
                   onChange={(event) => {
                     chooseFailureSound(event.target.files?.[0])
                     event.target.value = ''
                   }}
                 />
                 <button type="button" className="module-btn" disabled={failureSoundUploadMutation.isPending} onClick={() => failureSoundInputRef.current?.click()}><KemoIcon name="upload" size={15} />{failureSoundUploadMutation.isPending ? tr('上传中…') : tr('上传音效')}</button>
                 <button type="button" className="module-btn" disabled={!failureSoundQuery.data?.available || failureSoundPreviewing} onClick={() => { void previewFailureSound() }}><KemoIcon name="play" size={15} />{failureSoundPreviewing ? tr('试听中…') : tr('试听')}</button>
                 <button type="button" className="module-btn" disabled={!failureSoundQuery.data?.available || failureSoundDeleteMutation.isPending} onClick={() => failureSoundDeleteMutation.mutate()}><KemoIcon name="trash" size={15} />{tr("清除")}</button>
               </div>
               {failureSoundFeedback ? <div className="settings-inline-feedback completion-sound-feedback" role="status">{failureSoundFeedback}</div> : null}
             </div>
           </article> : null}
         </> : null}

        {tab === 'provider' && userDraft ? <>
          <ConfigSaveBar label="保存模型与 Provider" description="保存后从下一次 Run 开始使用，不对运行中的请求热切换协议。" pending={savePending || providerConfigSaving} saved={savedLabel === '保存模型与 Provider'} onSave={saveProvider} />
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('核心连接')}</strong><span>{tr('Provider 类型只允许 chat 或 kemo；运行中不会跨协议自动回退。')}</span></div>
            <SettingRow title="Provider 类型" description={userDraft.provider.type === 'chat' ? '标准 /v1/chat/completions，保证文本、工具和图片输入基线' : '原生 Kemo Provider，支持网关声明的完整能力'} source="user" control={<ProviderSelect value={userDraft.provider.type} onChange={(value) => {
              setUserDraft({
                ...userDraft,
                provider: {
                  ...userDraft.provider,
                  type: value,
                  reasoning_effort: value === 'kemo'
                    ? normalizeKemoReasoningEffort(userDraft.provider.reasoning_effort)
                    : normalizeReasoningEffort(userDraft.provider.reasoning_effort),
                },
              })
            }} />} />
            <SettingRow title={tr("模型")} description={modelPickerEnabled ? modelPickerDescription : '主对话模型标识，可自由填写或修改'} source="user" control={<ModelSelectField
              label={tr("模型")}
              value={userDraft.provider.model}
              placeholder={tr('输入模型名称')}
              models={providerModels}
              enabled={modelPickerEnabled}
              onChange={(model) => setUserDraft({ ...userDraft, provider: { ...userDraft.provider, model } })}
            />} />
            {userDraft.provider.type === storedProviderType && catalogMessage ? <SettingRow
              title={storedProviderType === 'kemo' ? 'Kemo 模型目录' : tr('Chat · Provider 模型 API')} description={catalogMessage}
              control={providerModelsQuery.isFetching ? null : <StatusChip status={providerModelsQuery.isError ? 'error' : 'configured'}>{providerModelsQuery.isError ? tr('未拉取') : tr('API 有效')}</StatusChip>} /> : null}
            <SettingRow title="Base URL" description="chat 模式自动补全 /v1；kemo 模式使用协议根地址" source="user" control={<input className="config-field" aria-label="Base URL" value={userDraft.provider.base_url} onChange={(event) => setUserDraft({ ...userDraft, provider: { ...userDraft.provider, base_url: event.target.value } })} />} />
            <SettingRow title="API Key" description="已保存的密钥只显示脱敏占位；不修改就不会覆盖" source="user" control={<input className="config-field" type="password" autoComplete="new-password" aria-label="API Key" placeholder={tr("未配置")} value={userDraft.provider.api_key} onChange={(event) => setUserDraft({ ...userDraft, provider: { ...userDraft.provider, api_key: event.target.value } })} />} />
            <SettingRow title="密钥环境变量" description="指定密钥读取来源；已填写的 API Key 优先。留空使用协议默认环境变量。" source="user" control={<select className="config-field settings-choice" aria-label={tr('密钥环境变量')} value={userDraft.provider.api_key_env} onChange={(event) => setUserDraft({ ...userDraft, provider: { ...userDraft.provider, api_key_env: event.target.value } })}>
              <option value="">{tr('使用默认环境变量')}</option>
              {['KEMO_API_KEY', 'OPENAI_API_KEY', 'DEEPSEEK_API_KEY', 'ANTHROPIC_API_KEY'].map((name) => <option key={name} value={name}>{name}</option>)}
            </select>} />
            <SettingRow title="流式输出" description="控制 Provider 原生流式；Web 消息通道仍使用 SSE" source="user" control={<Toggle checked={userDraft.provider.stream} label="流式输出" onChange={(value) => setUserDraft({ ...userDraft, provider: { ...userDraft.provider, stream: value } })} />} />
            <SettingRow
              title="思考强度"
              description={kemoReasoningDescription}
              source="user"
              control={userDraft.provider.type === 'chat'
                ? <ReasoningEffortSelect ariaLabel={tr('思考强度')} value={normalizeReasoningEffort(userDraft.provider.reasoning_effort)} onChange={(reasoningEffort) => setUserDraft({ ...userDraft, provider: { ...userDraft.provider, reasoning_effort: reasoningEffort } })} />
                : kemoReasoningAvailable
                  ? <ReasoningEffortSelect ariaLabel={tr('思考强度')} value={userDraft.provider.reasoning_effort} options={kemoReasoningOptions} onChange={(reasoningEffort) => setUserDraft({ ...userDraft, provider: { ...userDraft.provider, reasoning_effort: reasoningEffort } })} />
                  : <ReasoningEffortSelect
                    ariaLabel={tr('思考强度')}
                    value={userDraft.provider.reasoning_effort}
                    options={[]}
                    emptyLabel={providerCapabilitiesQuery.isPending && providerCapabilitiesEnabled ? tr('读取能力中…') : tr('推理不可用')}
                    disabled
                    onChange={() => undefined}
                  />}
            />
            <SettingRow title="主模型支持图片输入" description="只在已确认当前主模型能够接收图片时开启；框架不会根据模型名称猜测" source="user" control={<Toggle checked={userDraft.provider.supports_image_input} label="主模型支持图片输入" onChange={(value) => setUserDraft({ ...userDraft, provider: { ...userDraft.provider, supports_image_input: value } })} />} />
            {userDraft.provider.type === 'kemo' ? <>
              <SettingRow title="主模型支持音频输入" description="仅 Kemo 模式；仍以网关能力声明为最终依据" source="user" control={<Toggle checked={userDraft.provider.supports_audio_input} label="主模型支持音频输入" onChange={(value) => setUserDraft({ ...userDraft, provider: { ...userDraft.provider, supports_audio_input: value } })} />} />
              <SettingRow title="主模型支持视频输入" description="仅 Kemo 模式；未开启时由视频理解专用模型处理" source="user" control={<Toggle checked={userDraft.provider.supports_video_input} label="主模型支持视频输入" onChange={(value) => setUserDraft({ ...userDraft, provider: { ...userDraft.provider, supports_video_input: value } })} />} />
              <SettingRow title="主模型支持普通文件输入" description="仅 Kemo 模式；未直传时可用文件理解专用模型，未配置则使用 file 工具" source="user" control={<Toggle checked={userDraft.provider.supports_file_input} label="主模型支持普通文件输入" onChange={(value) => setUserDraft({ ...userDraft, provider: { ...userDraft.provider, supports_file_input: value } })} />} />
            </> : null}
          </article>
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr("子智能体模型")}</strong><span>{tr("按任务档位指定专用模型；留空时使用主对话模型。")}</span></div>
            <div>{agentModelFields.map((field) => <SettingRow key={field.key} title={field.label} description={field.description} source="user" control={<ModelSelectField
              label={field.label}
              value={userDraft.agent_models[field.key]}
              placeholder={tr('继承主对话模型')}
              models={providerModels}
              enabled={modelPickerEnabled}
              onChange={(model) => setUserDraft({ ...userDraft, agent_models: { ...userDraft.agent_models, [field.key]: model } })}
            />} />)}</div>
          </article>
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr("多模态模型")}</strong><span>{tr("为不同能力指定专用模型；留空表示不指定专用模型。")}</span></div>
            <div>
              <SettingRow title="图片路由" description="自动模式优先主模型，不支持图片时改用专用视觉模型" source="user" control={<VisionRoutingSelect value={userDraft.multimodal_routing.vision} onChange={(vision) => setUserDraft({ ...userDraft, multimodal_routing: { vision } })} />} />
              {multimodalFields.map((field) => <SettingRow key={field.key} title={field.label} description={field.description} source="user" control={<ModelSelectField
                label={field.label}
                value={userDraft.multimodal_models[field.key]}
                placeholder={tr('未指定')}
                models={providerModels}
                enabled={modelPickerEnabled}
                onChange={(model) => setUserDraft({ ...userDraft, multimodal_models: { ...userDraft.multimodal_models, [field.key]: model } })}
              />} />)}
            </div>
          </article>
        </> : null}

        {tab === 'users' ? <>
          <article className="setting-section current-user-section">
            <div className="setting-section-head"><strong>{tr('当前用户')}</strong><span>{tr('每个 Web 窗口只激活一个 users/<user_id> 目录。')}</span></div>
            <div className="current-user-card"><span className="user-card-avatar">{user.slice(0, 1).toUpperCase()}</span><span><strong>{user}</strong><small>users/{user} {tr('· 当前配置、历史、知识与记忆空间')}</small></span><StatusChip status="enabled">{tr("已载入")}</StatusChip></div>
          </article>
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('可切换用户')}</strong><span>{tr('逐行选择目标用户；切换后会清空当前会话选择，并重新读取目标用户的运行配置。')}</span></div>
            {chatRunning && <div className="settings-user-lock" role="status"><KemoIcon name="lock" size={17} /><span><strong>{tr('对话运行中，暂不可切换')}</strong><small>{tr('请等待本轮结束，或先在对话页停止运行。')}</small></span></div>}
            <div className="settings-user-list" aria-label={tr('可切换用户列表')}>
              {settingsQuery.data?.users.filter((name) => name !== user).map((name) => <button
                type="button"
                className="settings-user-row"
                aria-label={tr('切换到用户 {name}', { name })}
                disabled={chatRunning}
                key={name}
                onClick={() => switchUser(name)}
              >
                <span className="user-card-avatar">{name.slice(0, 1).toUpperCase()}</span>
                <span><strong>{name}</strong><small>users/{name} {tr('· 点击切换到此用户空间')}</small></span>
                <span className="settings-user-action">{chatRunning ? tr('已锁定') : tr('切换')}</span>
              </button>)}
              {!settingsQuery.data?.users.some((name) => name !== user) && <div className="settings-user-empty">{tr('当前没有其他可切换用户。')}</div>}
            </div>
          </article>
        </> : null}

        {tab === 'memory' && globalDraft && userDraft ? <>
          <ConfigSaveBar label="保存记忆与上下文" description="自动注入总开关与上下文参数保存到全局；分类开关和各层注入上限保存到当前用户。" pending={savePending} saved={savedLabel === '保存记忆与上下文'} onSave={saveMemory} />
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('CardStream 上下文')}</strong><span>{tr('每次主请求前检查容量，RAW 始终保留。')}</span></div>
            <SettingRow title="Token 上限" description="界面显示的窗口容量；模型未声明最大输入和上下文窗口时，也作为压缩容量兜底" source="global" control={<NumberInput label={tr('Token 上限')} value={globalDraft.agents.token_limit} min={1} onChange={(value) => setGlobalDraft({ ...globalDraft, agents: { ...globalDraft.agents, token_limit: value } })} />} />
            <ContextCompressionSettings draft={globalDraft.agents} saved={buildGlobalDraft(record(globalConfigQuery.data?.config)).agents}
              snapshot={overview?.context_snapshot} runId={chatRunId} running={chatRunning || persistedRunStatus === 'active'} language={ui.language}
              onChange={agents => setGlobalDraft({ ...globalDraft, agents })} />
            <SettingRow title="历史压缩比例" description="按当前历史和可用预算计算软目标；容量允许时保留必要的近期上下文。" source="global" control={<div className="config-range"><input type="range" aria-label={tr('历史压缩比例')} min="0.05" max="0.95" step="0.05" value={globalDraft.agents.token_compression_ratio} onChange={(event) => setGlobalDraft({ ...globalDraft, agents: { ...globalDraft.agents, token_compression_ratio: Number(event.target.value) } })} /><b>{Math.round(globalDraft.agents.token_compression_ratio * 100)}%</b></div>} />
            <SettingRow title="输出预留" description="为主模型生成预留的 Token；独立输入上限不会被重复扣减" source="global" control={<NumberInput label={tr('输出预留')} value={globalDraft.agents.output_reserve} min={1} onChange={(value) => setGlobalDraft({ ...globalDraft, agents: { ...globalDraft.agents, output_reserve: value } })} />} />
          </article>
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('记忆注入')}</strong><span>{tr('按文件数量截断单次 Prompt，不限制磁盘中的记忆库存。')}</span></div>
            <SettingRow title="记忆模式" description="仅影响当前用户；可继承全局默认，或单独选择陪伴模式和工作模式。" source="user" control={<select className="config-field settings-choice" aria-label={tr('记忆模式')} value={userDraft.memory.profile || ''} onChange={(event) => setUserDraft({ ...userDraft, memory: { ...userDraft.memory, profile: event.target.value || undefined } })}>
              <option value="">{tr('继承全局默认')} · {record(globalConfigQuery.data?.config.memory).profile === 'work' ? tr('工作模式') : tr('陪伴模式')}</option>
              <option value="companion">{tr('陪伴模式')}</option><option value="work">{tr('工作模式')}</option>
            </select>} />
            <div className="memory-injection-card">
              <SettingRow title="自动注入记忆" description="关闭后仍可通过工具检索记忆。" source="global" control={<Toggle checked={globalDraft.memory.prompt_injection} label="自动注入记忆" onChange={(value) => setGlobalDraft({ ...globalDraft, memory: { ...globalDraft.memory, prompt_injection: value } })} />} />
              {!globalDraft.memory.prompt_injection ? <p className="settings-injection-status" role="status">{tr('总开关已关闭，用户选择将在开启后生效。')}</p> : null}
              <div className="memory-injection-options" role="group" aria-label={tr('记忆注入')}>
                <SettingRow title="注入层级记忆" description="周、月、半年及永久记忆。" source="user" control={<Toggle checked={userDraft.memory.tiered_prompt_injection} label="注入层级记忆" onChange={(value) => setUserDraft({ ...userDraft, memory: { ...userDraft.memory, tiered_prompt_injection: value } })} />} />
                <SettingRow title="注入临时重要记忆" description="普通变化按段标记失效；遗忘、暂停使用或来源异常时阻止注入。" source="user" control={<Toggle checked={userDraft.memory.important_prompt_injection} label="注入临时重要记忆" onChange={(value) => setUserDraft({ ...userDraft, memory: { ...userDraft.memory, important_prompt_injection: value } })} />} />
              </div>
            </div>
            <SettingRow title="热画像取材" description="与分层注入独立。永久层只取稳定的关系偏好，不会注入整层正文。" source="user" control={
              <div role="group" aria-label={tr('热画像取材')} style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
                {Object.entries({ seven_days: '七日', one_month: '一月', half_year: '半年', permanent: '永久偏好' }).map(([tier, label]) => {
                  const selected = userDraft.memory.portrait_sources ?? []
                  return <label key={tier} style={{ display: 'inline-flex', alignItems: 'center', gap: 5 }}>
                    <input type="checkbox" checked={selected.includes(tier)} onChange={event => setUserDraft({ ...userDraft, memory: {
                      ...userDraft.memory, portrait_sources: event.target.checked ? [...selected, tier] : selected.filter(t => t !== tier),
                    } })} />{tr(label)}
                  </label>
                })}
              </div>
            } />
            <SettingRow title="周记忆上限" description="seven_days 层单次最多注入的文件数量" source="user" control={<NumberInput label={tr('周记忆上限')} value={userDraft.memory.temporary_injection_limits.seven_days} onChange={(value) => setUserDraft({ ...userDraft, memory: { ...userDraft.memory, temporary_injection_limits: { ...userDraft.memory.temporary_injection_limits, seven_days: value } } })} />} />
            <SettingRow title="月记忆上限" description="one_month 层单次最多注入的文件数量" source="user" control={<NumberInput label={tr('月记忆上限')} value={userDraft.memory.temporary_injection_limits.one_month} onChange={(value) => setUserDraft({ ...userDraft, memory: { ...userDraft.memory, temporary_injection_limits: { ...userDraft.memory.temporary_injection_limits, one_month: value } } })} />} />
            <SettingRow title="半年记忆上限" description="half_year 层单次最多注入的文件数量" source="user" control={<NumberInput label={tr('半年记忆上限')} value={userDraft.memory.temporary_injection_limits.half_year} onChange={(value) => setUserDraft({ ...userDraft, memory: { ...userDraft.memory, temporary_injection_limits: { ...userDraft.memory.temporary_injection_limits, half_year: value } } })} />} />
          </article>
        </> : null}

        {tab === 'permissions' && userDraft ? <>
          <ConfigSaveBar label="保存权限边界" description="知识范围与模块白名单写入当前用户配置；知识图谱外挂由普通拓展和插件权限控制。" pending={savePending} saved={savedLabel === '保存权限边界'} onSave={savePermissions} />
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('知识库开关')}</strong><span>{tr('用户知识库始终有效；以下开关控制额外知识层。')}</span></div>
            <SettingRow title="使用共享知识库" description="将 knowledge/share 加入当前用户知识范围" source="user" control={<Toggle checked={userDraft.knowledge.use_shared} label="使用共享知识库" onChange={(value) => setUserDraft({ ...userDraft, knowledge: { ...userDraft.knowledge, use_shared: value } })} />} />
            <SettingRow title="使用全局知识库" description="将 knowledge/global 加入当前用户知识范围" source="user" control={<Toggle checked={userDraft.knowledge.use_global} label="使用全局知识库" onChange={(value) => setUserDraft({ ...userDraft, knowledge: { ...userDraft.knowledge, use_global: value } })} />} />
          </article>
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('来源白名单')}</strong><span>{tr('输入资源 ID 后按 Enter 或逗号添加；空白名单表示全部允许。')}</span></div>
            <SettingRow title="拓展数据注入" description="控制全部拓展数据是否进入系统提示词；关闭后仍可运行和主动调用拓展" source="user" control={<Toggle checked={userDraft.expand.prompt_injection} label="拓展数据注入" onChange={(value) => setUserDraft({ ...userDraft, expand: { ...userDraft.expand, prompt_injection: value } })} />} />
            <SettingRow title="感知数据注入" description="控制全部感知数据是否进入系统提示词；关闭后后台采集仍可继续" source="user" control={<Toggle checked={userDraft.perception.prompt_injection} label="感知数据注入" onChange={(value) => setUserDraft({ ...userDraft, perception: { ...userDraft.perception, prompt_injection: value } })} />} />
            <SettingRow title="共享技能白名单" description="skills 中允许进入主智能体 Prompt 的共享技能" source="user" control={<TagInput label={tr('共享技能白名单')} value={userDraft.skills.shared_whitelist} onChange={(value) => setUserDraft({ ...userDraft, skills: { shared_whitelist: value } })} />} />
            <SettingRow title="共享拓展白名单" description="expand/share 中允许加载的模块" source="user" control={<TagInput label={tr('共享拓展白名单')} value={userDraft.expand.shared_whitelist} onChange={(value) => setUserDraft({ ...userDraft, expand: { ...userDraft.expand, shared_whitelist: value } })} />} />
            <SettingRow title="全局拓展白名单" description="expand/global 中允许加载的模块" source="user" control={<TagInput label={tr('全局拓展白名单')} value={userDraft.expand.global_whitelist} onChange={(value) => setUserDraft({ ...userDraft, expand: { ...userDraft.expand, global_whitelist: value } })} />} />
            <SettingRow title="全局感知白名单" description="sense 中允许注入的模块" source="user" control={<TagInput label={tr('全局感知白名单')} value={userDraft.perception.global_whitelist} onChange={(value) => setUserDraft({ ...userDraft, perception: { ...userDraft.perception, global_whitelist: value } })} />} />
            <SettingRow title="插件白名单" description="控制 Provider 工具 Schema 与插件 Prompt 清单" source="user" control={<TagInput label={tr('插件白名单')} value={userDraft.plugins.whitelist} onChange={(value) => setUserDraft({ ...userDraft, plugins: { ...userDraft.plugins, whitelist: value } })} />} />
          </article>
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('插件操作权限')}</strong><span>{tr('仅允许勾选的操作类型；全部关闭时不授予插件操作权限。')}</span></div>
            <SettingRow title="允许的插件操作" description="控制插件工具的读取、写入、删除和外部访问；与模块网页的授权分开设置。" source="user" control={<div className="settings-permission-options" role="group" aria-label={tr('允许的插件操作')}>
              {([['read', '读取'], ['write', '写入'], ['delete', '删除'], ['external', '外部访问']] as const).map(([key, label]) => <label key={key}><input type="checkbox" aria-label={`${tr('插件权限')} · ${tr(label)}`} checked={userDraft.plugins.permissions.includes(key)} onChange={(event) => setUserDraft({ ...userDraft, plugins: { ...userDraft.plugins, permissions: event.target.checked ? [...userDraft.plugins.permissions, key] : userDraft.plugins.permissions.filter((value) => value !== key) } })} />{tr(label)}</label>)}
            </div>} />
          </article>
        </> : null}

        {tab === 'runtime' && userDraft && globalDraft ? <>
          <ConfigSaveBar label="保存运行限制" description="运行限制属于全局默认；任务计划自动接受为当前用户偏好。" pending={savePending} saved={savedLabel === '保存运行限制'} onSave={saveRuntime} />
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('工具执行')}</strong><span>{tr('分别约束工具等待时间、单轮调用总数以及连续重复或失败行为。')}</span></div>
            <SettingRow title="工具调用超时（秒）" description="单个工具执行的最长等待时间" source="global" control={<NumberInput label={tr('工具调用超时')} value={globalDraft.tools.timeout} min={1} onChange={(value) => setGlobalDraft({ ...globalDraft, tools: { ...globalDraft.tools, timeout: value } })} />} />
            <SettingRow title="单个工具最大连续使用上限" description="仅当工具名称和完整参数连续完全相同时累计；参数变化后重新计数" source="global" control={<NumberInput label={tr('单个工具最大连续使用上限')} value={globalDraft.tools.consecutive_identical_call_limit} min={1} onChange={(value) => setGlobalDraft({ ...globalDraft, tools: { ...globalDraft.tools, consecutive_identical_call_limit: value } })} />} />
            <SettingRow title="工具参数异常重试次数" description="无效批次不执行，模型可修正参数或改用等价调用；0 表示禁用纠错。" source="global" control={<NumberInput label={tr('工具参数异常重试次数')} value={globalDraft.tools.invalid_tool_arguments_retries} min={0} max={MAX_TOOL_ARGUMENT_RETRIES} onChange={(value) => setGlobalDraft({ ...globalDraft, tools: { ...globalDraft.tools, invalid_tool_arguments_retries: value } })} />} />
            <SettingRow title="连续工具失败上限" description="达到上限后，本轮临时移除该工具" source="global" control={<NumberInput label={tr('连续工具失败上限')} value={globalDraft.history.consecutive_tool_fail_limit} min={1} onChange={(value) => setGlobalDraft({ ...globalDraft, history: { consecutive_tool_fail_limit: value } })} />} />
          </article>
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr("任务计划")}</strong><span>{tr('控制计划是否需要批准，以及单个计划的最大步骤数。')}</span></div>
            <SettingRow title="自动接受任务计划" description="开启后跳过人工批准；只影响当前用户" source="user" control={<Toggle checked={userDraft.task_plan.auto_accept} label="自动接受任务计划" onChange={(value) => setUserDraft({ ...userDraft, task_plan: { ...userDraft.task_plan, auto_accept: value } })} />} />
            <SettingRow title="审批超时后继续执行" description="仅对之后在 Web 聊天中新建且待批准的计划生效；30 分钟未回应会自动继续。" source="user" control={<Toggle checked={userDraft.task_plan.auto_accept_on_timeout} disabled={userDraft.task_plan.auto_accept} label="审批超时后继续执行" onChange={(value) => setUserDraft({ ...userDraft, task_plan: { ...userDraft.task_plan, auto_accept_on_timeout: value } })} />} />
            <SettingRow title="交互式决策" description="允许智能体在运行中提问，支持选项和自定义回复；30 分钟未回答时自主继续" source="user" control={<Toggle checked={userDraft.interactive_decisions.enabled} label="交互式决策" onChange={(value) => setUserDraft({ ...userDraft, interactive_decisions: { enabled: value } })} />} />
            <SettingRow title="任务计划最大步骤" description="单个计划允许生成的最大步骤数" source="global" control={<NumberInput label={tr('任务计划最大步骤')} value={globalDraft.task_plan.max_steps} min={1} onChange={(value) => setGlobalDraft({ ...globalDraft, task_plan: { max_steps: value } })} />} />
          </article>
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('调度与超时')}</strong><span>{tr('控制 Cron 扫描频率和子代理默认执行期限。')}</span></div>
            <SettingRow title="定时任务历史保留天数" description="默认 7 天；填 0 则持续可见。过期终态会话从目录隐藏，RAW 原文和旧用户文件不被删除。" source="global" control={<NumberInput label={tr('定时任务历史保留天数')} value={globalDraft.cron.history_retention_days} min={0} max={3650} onChange={(value) => setGlobalDraft({ ...globalDraft, cron: { ...globalDraft.cron, history_retention_days: value } })} />} />
            <SettingRow title="闲置会话兜底阈值（秒）" description="默认 90 分钟；超过阈值的离线会话进入记忆队列并关闭，最小 3600 秒。" source="global" control={<NumberInput label={tr('闲置会话兜底阈值')} value={globalDraft.cron.session_idle_close_seconds} min={3600} onChange={(value) => setGlobalDraft({ ...globalDraft, cron: { ...globalDraft.cron, session_idle_close_seconds: value } })} />} />
            <SettingRow title="Cron 轮询间隔（秒）" description="统一后台调度器检查到期任务的频率" source="global" control={<NumberInput label={tr('Cron 轮询间隔')} value={globalDraft.cron.poll_interval} min={1} onChange={(value) => setGlobalDraft({ ...globalDraft, cron: { ...globalDraft.cron, poll_interval: value } })} />} />
            <SettingRow title="代理默认超时（秒）" description="有界子代理与未单独设定时限的用户定时任务共用此默认值。" source="global" control={<NumberInput label={tr('代理默认超时')} value={globalDraft.agent_runtime.default_timeout} min={1} onChange={(value) => setGlobalDraft({ ...globalDraft, agent_runtime: { ...globalDraft.agent_runtime, default_timeout: value } })} />} />
          </article>
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('Provider 并发控制')}</strong><span>{tr('所有来源共享 Provider 总闸，工具执行期间不会占用槽位。')}</span></div>
            <SettingRow title="Provider 最大重试次数" description="默认 3 次额外重试，硬上限 5；仅在尚未产生可见输出且错误可安全重试时生效，不重跑工具。" source="global" control={<NumberInput label={tr('Provider 最大重试次数')} value={globalDraft.provider_runtime.max_retries} min={0} max={5} onChange={(value) => setGlobalDraft({ ...globalDraft, provider_runtime: { ...globalDraft.provider_runtime, max_retries: value } })} />} />
            <SettingRow title="最大并发请求数" description="同时访问 LLM API 的请求上限；超出后等待空闲槽位" source="global" control={<NumberInput label={tr('最大并发请求数')} value={globalDraft.provider_runtime.max_concurrent_requests} min={1} max={50} onChange={(value) => setGlobalDraft({ ...globalDraft, provider_runtime: { ...globalDraft.provider_runtime, max_concurrent_requests: value } })} />} />
            <SettingRow title="信号量等待超时（秒）" description="等待 Provider 空闲的最长时间；超时后明确返回拥塞错误" source="global" control={<NumberInput label={tr('信号量等待超时')} value={globalDraft.provider_runtime.request_semaphore_timeout} min={1} max={600} onChange={(value) => setGlobalDraft({ ...globalDraft, provider_runtime: { ...globalDraft.provider_runtime, request_semaphore_timeout: value } })} />} />
          </article>
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('Web 与消息并发')}</strong><span>{tr('限制单用户跨会话聊天数量和外部消息积压深度。')}</span></div>
            <SettingRow title="单用户最大并发聊天" description="同一用户跨 session 的并发上限；超出后进入等待区" source="global" control={<NumberInput label={tr('单用户最大并发聊天')} value={globalDraft.web.max_concurrent_chats} min={1} max={20} onChange={(value) => setGlobalDraft({ ...globalDraft, web: { ...globalDraft.web, max_concurrent_chats: value } })} />} />
            <SettingRow title="Web 排队槽位上限" description="并发已满后允许等待的请求数；再超出返回 503" source="global" control={<NumberInput label={tr('Web 排队槽位上限')} value={globalDraft.web.max_pending_chats} min={0} max={50} onChange={(value) => setGlobalDraft({ ...globalDraft, web: { ...globalDraft.web, max_pending_chats: value } })} />} />
            <SettingRow title="Web 排队超时（秒）" description="排队等待的最长时间；超时返回 503 与 Retry-After" source="global" control={<NumberInput label={tr('Web 排队超时')} value={globalDraft.web.pending_chat_timeout} min={1} max={120} onChange={(value) => setGlobalDraft({ ...globalDraft, web: { ...globalDraft.web, pending_chat_timeout: value } })} />} />
            <SettingRow title="消息路由队列上限" description="外部消息工作线程之外允许积压的数量；0 表示无界" source="global" control={<NumberInput label={tr('消息路由队列上限')} value={globalDraft.message.max_queued_messages} min={0} max={200} onChange={(value) => setGlobalDraft({ ...globalDraft, message: { ...globalDraft.message, max_queued_messages: value } })} />} />
          </article>
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('子代理队列与 Cron 退避')}</strong><span>{tr('隔离用户级后台代理，并在 Provider 高负载时推迟重型定时任务。')}</span></div>
            <SettingRow title="子代理队列上限" description="单用户 background_serial 子代理的最大等待数；0 表示无界" source="global" control={<NumberInput label={tr('子代理队列上限')} value={globalDraft.agent_runtime.queue_maxsize} min={0} max={200} onChange={(value) => setGlobalDraft({ ...globalDraft, agent_runtime: { ...globalDraft.agent_runtime, queue_maxsize: value } })} />} />
            <SettingRow title="Cron 自动退避" description="Provider 繁忙时跳过本轮重型 Cron；感知和拓展采集仍执行" source="global" control={<Toggle checked={globalDraft.cron.avoid_congestion} label="Cron 自动退避" onChange={(value) => setGlobalDraft({ ...globalDraft, cron: { ...globalDraft.cron, avoid_congestion: value } })} />} />
            <SettingRow title="退避触发阈值" description={`Provider 可用槽位低于 ${Math.round(globalDraft.cron.congestion_threshold_ratio * 100)}% 时触发`} source="global" control={<div className="config-range"><input type="range" aria-label={tr('退避触发阈值')} min="0.05" max="1" step="0.05" value={globalDraft.cron.congestion_threshold_ratio} onChange={(event) => setGlobalDraft({ ...globalDraft, cron: { ...globalDraft.cron, congestion_threshold_ratio: Number(event.target.value) } })} /><b>{Math.round(globalDraft.cron.congestion_threshold_ratio * 100)}%</b></div>} />
          </article>
          <article className={`settings-restart-card ${restartState === 'waiting' || restartState === 'restarting' ? 'is-restarting' : ''}`}>
            <span className="settings-restart-icon"><KemoIcon name="power" size={20} /></span>
            <span className="settings-restart-copy">
              <strong>{tr('重启智能体')}</strong>
              <small>{chatRunning ? tr('当前对话正在运行，请结束或停止后再重启。') : tr('关闭当前 Web 与 RuntimeHost，并使用当前网页端口重新启动。')}</small>
            </span>
            <button
              type="button"
              className="settings-restart-button"
              disabled={chatRunning || restartState === 'restarting' || restartState === 'waiting'}
              onClick={() => { setRestartMessage(''); setRestartCanForce(false); setRestartState('confirming') }}
            ><KemoIcon name="power" size={15} />{restartState === 'failed' ? tr('重新尝试') : tr('重启智能体')}</button>
            {restartMessage ? <div className={`settings-restart-status ${restartState === 'failed' ? 'error' : ''}`} role="status">
              <span className="settings-restart-status-message">{restartState === 'restarting' || restartState === 'waiting' ? <KemoIcon name="spinner" size={14} /> : null}{restartMessage}</span>
              {restartCanForce ? <button type="button" className="settings-force-restart-button" onClick={() => setRestartState('confirming-force')}><KemoIcon name="power" size={13} />{tr('强制重启')}</button> : null}
            </div> : null}
          </article>
          {restartState === 'confirming' || restartState === 'confirming-force' ? <SystemRestartConfirmation
            force={restartState === 'confirming-force'} onClose={closeRestartConfirmation}
            onConfirm={() => void confirmRestart(restartState === 'confirming-force')} /> : null}
        </> : null}

        {globalConfigQuery.data ? <AdvancedSettings key={user} active={tab === 'advanced'} config={globalConfigQuery.data.config} pending={savePending} saved={savedLabel === '保存高级配置'} onSave={submit} /> : null}

        {tab === 'version' && versionQuery.data ? <>
          <article className="setting-section version-overview-section">
            <div className="setting-section-head"><strong>{tr('当前版本')}</strong><span>{tr('只读展示项目内的版本声明，不提供检查、下载或更新功能。')}</span></div>
            <SettingRow title="项目" description="当前运行的智能体框架" control={<span className="settings-version-name">{versionQuery.data.name}</span>} />
            <SettingRow title="正式版本" description="来自项目根目录 version.json" control={<span className="settings-version-value primary">{versionLabel(versionQuery.data.version)}</span>} />
            {versionQuery.data.compatibility?.['kemo-adapter-api'] ? <SettingRow title="配套 Kemo 网关" description="已确认匹配当前 Kemo 2.0 线路协议" control={<span className="settings-version-value">v{versionQuery.data.compatibility['kemo-adapter-api']}</span>} /> : null}
            <SettingRow title="版本结构" description="version.json 使用的结构版本" control={<span className="settings-version-value">Schema {versionQuery.data.schema_version || tr('未声明')}</span>} />
            <SettingRow title="页面能力" description="此栏目只能查看版本信息" control={<span className="settings-version-readonly">{tr("只读")}</span>} />
          </article>
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('配置 Schema 版本')}</strong><span>{tr('目标版本来自代码；记忆实际版本来自当前用户的数据库。')}</span></div>
            {schemaVersions && <>
              <SettingRow title="配置结构版本" description="config/global_config.yaml → schema_version" control={<span className="settings-version-value" aria-label={tr('配置结构 Schema 版本')}>{schemaVersions.config_schema}</span>} />
              <SettingRow title="卡片目标 Schema" description="当前框架代码声明的版本" control={<span className="settings-version-value" aria-label={tr('卡片目标 Schema')}>{schemaVersions.card_schema}</span>} />
            </>}
            <SettingRow title="记忆目标 Schema" description="当前框架的迁移目标" control={<span className="settings-version-value" aria-label={tr('记忆目标 Schema')}>{memoryStorage?.target_schema ?? '—'}</span>} />
            <SettingRow title="记忆实际 Schema" description="只读检查，不创建或升级记忆库" control={<span className="settings-version-value" aria-label={tr('记忆实际 Schema')}>{
              settingsQuery.isError ? tr('不可读取') : settingsQuery.isPending && user ? tr('读取中…')
                : memoryStorage?.state === 'uninitialized' ? tr('未初始化') : memoryStorage?.current_schema ?? tr('不可读取')
            }</span>} />
          </article>
          <article className="setting-section">
            <div className="setting-section-head"><strong>{tr('组件版本')}</strong><span>{tr('分别查看核心引擎、子代理、插件生态和 Web 界面的版本声明。')}</span></div>
            {versionQuery.data.components.map((component) => <SettingRow
              key={component.id}
              title={component.description || component.id}
              description={`组件标识：${component.id}`}
              control={<span className="settings-version-value">{versionLabel(component.version)}</span>}
            />)}
            {!versionQuery.data.components.length ? <div className="settings-version-empty">{tr('version.json 尚未声明组件版本。')}</div> : null}
          </article>
          <article className="setting-section settings-version-check-section">
            <div className="setting-section-head"><strong>{tr('云端版本检查')}</strong><span>{tr('只比较 GitHub 正式版本，不会下载文件、修改代码或执行更新。')}</span></div>
            <div className="settings-version-check-head">
              <span className="settings-version-check-intro">
                <span className="settings-version-check-icon"><KemoIcon name="cloud" size={20} /></span>
                <span className="settings-version-check-copy">
                  <strong>{versionChecking && !versionCheck ? tr('正在连接 GitHub…') : tr('检查是否存在新版本')}</strong>
                  <small>{versionCheck?.checked_at ? tr('上次检查：{time}', { time: versionCheckTime(versionCheck.checked_at) }) : tr('进入此栏目后自动检查，也可以随时手动重新检查。')}</small>
                </span>
              </span>
              <RefreshActionButton pending={versionChecking} label={versionCheck ? tr('重新检查') : tr('检查新版本')}
                pendingLabel="检查中…" onClick={checkVersionNow} iconSize={14} />
            </div>

            {versionCheckQuery.isError || versionCheckMutation.isError ? <div className="settings-version-check-result error" role="status">
              <strong>{tr('版本检查请求失败')}</strong>
              <span>{tr('Web 服务暂时无法完成请求，请稍后重新检查。')}</span>
            </div> : null}

            {versionCheck?.status === 'check_failed' ? <div className="settings-version-check-result error" role="status">
              <strong>{tr('无法完成云端版本检查')}</strong>
              <span>{versionCheck.error?.message || tr('云端版本信息暂时不可用，请稍后重试。')}</span>
            </div> : null}

            {versionCheck?.status === 'up_to_date' ? <div className="settings-version-check-result success" role="status">
              <strong>{tr('当前已是最新版本')}</strong>
              <span>{tr('本地')} {versionLabel(versionCheck.local_version || '')} · {tr('云端')} {versionLabel(versionCheck.remote_version || '')}</span>
            </div> : null}

            {versionCheck?.status === 'local_newer' ? <div className="settings-version-check-result info" role="status">
              <strong>{tr('本地版本高于云端正式版本')}</strong>
              <span>{tr('本地')} {versionLabel(versionCheck.local_version || '')} · {tr('云端')} {versionLabel(versionCheck.remote_version || '')} · {tr('无需执行更新。')}</span>
            </div> : null}

            {versionCheck?.status === 'update_available' ? <>
              <div className="settings-version-check-result available" role="status">
                <strong>{versionCheck.root_update_available === false
                  ? tr('发现组件更新')
                  : <>{tr('发现新版本')} {versionLabel(versionCheck.remote_version || '')}</>}</strong>
                <span>{versionCheck.managed_install ? tr('请通过原安装渠道更新。')
                  : checkOnly ? tr('部分本地版本较新，请先检查版本差异。')
                  : tr('当前为 {version}。网页端不会替您更新，请在项目根目录的终端中执行下方命令。', { version: versionLabel(versionCheck.local_version || '') })}</span>
              </div>
              <div className="settings-version-components" aria-label={tr('云端组件版本差异')}>
                {(versionCheck.components || []).map((component) => <div key={component.id} className={`settings-version-component ${component.status}`}>
                  <span><strong>{component.description}</strong><small>{component.id}</small></span>
                  <code>{versionLabel(component.local_version)} → {versionLabel(component.remote_version)}</code>
                  <b>{component.status === 'update_available' ? tr('待更新') : component.status === 'local_newer' ? tr('本地较新') : tr('已是最新')}</b>
                </div>)}
              </div>
              {versionCommands?.recommended ? <div className="settings-version-command">
                <span><small>{checkOnly ? tr('检查版本差异') : tr('推荐：完整更新')}</small><code>{versionCommands.recommended}</code></span>
                <button type="button" className={versionCopyState === 'copied' ? 'module-btn copy-feedback' : 'module-btn'} onClick={() => void copyVersionUpdateCommand()} aria-label={tr('复制更新命令')}>
                  <KemoIcon name={versionCopyState === 'copied' ? 'check' : 'copy'} size={14} />
                  {versionCopyState === 'copied' ? tr('已复制') : tr('复制命令')}
                </button>
                {versionCopyState === 'failed' ? <small className="settings-version-copy-error">{tr('复制失败，请手动选择命令。')}</small> : null}
              </div> : null}
            </> : null}
          </article>
        </> : null}

        {tab === 'about' ? <AboutSettings /> : null}
        {tab === 'licenses' ? <LicensesSettings /> : null}
        {tab === 'developer' ? <DeveloperSettings /> : null}

        {versionQuery.isLoading && tab === 'version' ? <div className="settings-loading">{tr('正在读取版本信息…')}</div> : null}
        {!infoTab && (userConfigQuery.isLoading || globalConfigQuery.isLoading) && tab !== 'appearance' && tab !== 'users' && tab !== 'version' ? <div className="settings-loading">{tr('正在读取结构化配置…')}</div> : null}
      </div>
    </div>
  </div></div>
}
