import { describeError } from '../i18n/errors'
import type { QueryClient } from '@tanstack/react-query'
import { ApiError, ChatRequestError, commandPlan, retryPlanStep, streamChat, withdrawIntegration } from '../api/client'
import { refreshSessionSummary } from '../api/sessionSummary'
import { t as tr } from '../i18n'
import type { ChatItem, OverviewResponse, PlanSummary, RunEvent } from '../types/api'
import { chatDraftKey, EMPTY_CHAT_DRAFT, useChatDraftStore, type ChatDraftSnapshot, type DraftPackageReference, type PendingUploadedFile } from '../store/chatDrafts'
import { useCompressionStatus } from '../store/compressionStatus'
import { randomUUID } from '../randomId'
import { packageReferencesKey } from '../market/api'
import { providerSaveFilter } from '../providerConfigSave'
import type { ShellOutletContext } from '../components/appShellTypes'
import { restoreRunSnapshot, updateContextWindow } from './runRecovery'
import {
  createDeltaEventBatcher,
  dropLastLiveRound,
  extractPlanSummary,
  finalizeCurrentRoundItems,
  isProvisionalRunError,
  isRetryAttemptProgress,
  prepareRunUserMessage,
  reduceRunEvent,
  resetCurrentRoundItemsForRetry,
  resetProviderResponseForRetry,
  resolveHistoryUserMessages,
} from './chatState'
import {
  createSessionId,
  eventId,
  isFailedRunCompletion,
  pendingInputAttachment,
  removeSubmittedUploads,
  type RunErrorNotice,
  type RunRetryNotice,
} from './chatRunSupport'

type AnyFn = (...args: any[]) => any
type MutableValue<T = any> = { current: T }

function recordCompression(client: QueryClient, user: string, sessionId: string, event: RunEvent) {
  if (event.type !== 'context_compression') return
  const status = event.metadata?.status
  useCompressionStatus.getState().setStatus(user, sessionId, {
    status: status === 'ready' || status === 'failed' ? status : 'started',
    trigger: String(event.metadata?.trigger || 'automatic'),
    historyTokensBefore: Math.max(0, Number(event.metadata?.history_tokens_before || 0)),
    historyTokensAfter: Math.max(0, Number(event.metadata?.history_tokens_after || 0)),
    absorbedCards: Math.max(0, Number(event.metadata?.absorbed_cards || 0)),
    content: String(event.content || ''),
  })
  if (status === 'ready') refreshSessionSummary(client, user, sessionId)
}

export interface SendWorkflowDependencies {
  draft: string
  packageReferences?: DraftPackageReference[]
  user: string
  running: boolean
  stopping: boolean
  uploading: boolean
  sessionId: string
  draftKey: string
  clientId: string
  persistedUserMessages: number
  editingSource: ChatDraftSnapshot['editingSource'] | null
  lastAttemptSessionRef: MutableValue<string>
  currentUserRef: MutableValue<string>
  currentLiveSessionRef: MutableValue<string>
  undoneRoundBaselineRef: MutableValue<{ sessionId: string; remainingRounds: number } | null>
  followOutputRef: MutableValue<boolean>
  locallyCommittedSessionRef: MutableValue<string>
  queryClient: QueryClient
  beginChatRun: AnyFn
  restoreChatRun: ShellOutletContext['restoreChatRun']
  setRunRetryNoticeFor: (user: string, sessionId: string, value: RunRetryNotice | null) => void
  setRunErrorNoticeFor: (user: string, sessionId: string, value: RunErrorNotice | null) => void
  setConversationBusy: AnyFn
  setDraft: AnyFn
  setPendingUploads: AnyFn
  setRunning: AnyFn
  setActiveRunId: AnyFn
  setShowFollowOutput: AnyFn
  setEditedSources: AnyFn
  updateChatRunItems: AnyFn
  setChatAbortController: AnyFn
  playCompletionSoundOnce: AnyFn
  playFailureSoundOnce: AnyFn
  refreshSessions: AnyFn
  isCurrentConversation: AnyFn
  moveDraft: AnyFn
  setSessionId: AnyFn
  refreshOverview: AnyFn
  finishChatRun: AnyFn
  setStopping: AnyFn
  createNewSession: () => Promise<string | undefined>
  creatingSendSessionRef: MutableValue<boolean>
}

export function createSendHandler(dependencies: SendWorkflowDependencies) {
  const {
    draft, packageReferences, user, running, stopping, uploading, sessionId, draftKey, clientId,
    persistedUserMessages, editingSource, lastAttemptSessionRef, currentUserRef,
    currentLiveSessionRef, undoneRoundBaselineRef,
    followOutputRef, locallyCommittedSessionRef, queryClient, beginChatRun, restoreChatRun,
    setRunRetryNoticeFor, setRunErrorNoticeFor, setConversationBusy, setDraft, setPendingUploads,
    setRunning, setActiveRunId, setShowFollowOutput,
    setEditedSources, updateChatRunItems, setChatAbortController,
    playCompletionSoundOnce, playFailureSoundOnce,
    refreshSessions, isCurrentConversation, moveDraft, setSessionId,
    refreshOverview, finishChatRun, setStopping, createNewSession, creatingSendSessionRef,
  } = dependencies

return async (
  promptOverride?: string,
  options: {
    sessionId?: string
    content?: Array<Record<string, unknown>>
    editIntegrationId?: string
    regenerate?: { content: string; integrationId: string; remainingRounds: number }
    historyUserMessages?: number
    uploadedFiles?: PendingUploadedFile[]
    packageReferences?: DraftPackageReference[]
    internalNextTurn?: boolean
    preserveDraft?: boolean
    userMessageId?: string
  } = {},
) => {
  // Only an explicit composer submission may replace the current edit.
  const currentEdit = useChatDraftStore.getState().drafts[draftKey]?.editingSource ?? null
  if (currentEdit !== editingSource || options.editIntegrationId !== editingSource?.integrationId) return false
  if (editingSource && (promptOverride !== undefined || !options.uploadedFiles || options.regenerate)) return false
  const prompt = (promptOverride ?? draft).trim()
  const uploadedFiles = options.uploadedFiles ?? []
  const references = options.packageReferences ?? (promptOverride === undefined ? packageReferences ?? [] : [])
  let content = options.content
  const hasContent = Boolean(content?.length)
  const unavailable = uploadedFiles.find(file => file.unavailable)
  if (unavailable) {
    setRunErrorNoticeFor(user, sessionId, {
      id: eventId('run-error'),
      message: unavailable.name + '：' + tr('附件不可用，请移除或重新上传。'),
    })
    return false
  }
  const paths = uploadedFiles.map(file => file.path)
  const checksums = Object.fromEntries(uploadedFiles.flatMap(file =>
    file.checksumSha256 ? [[file.path, file.checksumSha256]] : []))
  const uploadChecksums = Object.keys(checksums).length ? checksums : undefined
  if ((!prompt && !hasContent && !uploadedFiles.length) || !user || (!options.internalNextTurn && (running || stopping)) || uploading) return false
  const providerSavePending = () => {
    if (!queryClient.isMutating(providerSaveFilter(user))) return false
    setRunErrorNoticeFor(user, currentLiveSessionRef.current || sessionId, {
      id: eventId('provider-save'), message: tr('请等待 Provider 配置保存后再发送。'),
    })
    return true
  }
  if (providerSavePending()) return false
  if (creatingSendSessionRef.current) return false
  let activeSession = options.sessionId || sessionId
  if (!activeSession) {
    creatingSendSessionRef.current = true
    try {
      activeSession = await createNewSession() || ''
      if (!activeSession) return false
    } catch (error) {
      setRunErrorNoticeFor(user, currentLiveSessionRef.current, {
        id: eventId('run-error'),
        message: error instanceof Error ? error.message : '创建对话失败，请重试',
      })
      return false
    } finally { creatingSendSessionRef.current = false }
  }
  let historyUserMessages = resolveHistoryUserMessages(
    activeSession,
    sessionId,
    persistedUserMessages,
    options.historyUserMessages,
    editingSource,
    undoneRoundBaselineRef.current,
  )
  if (editingSource && editingSource.sessionId !== activeSession) return false
  const replacement = editingSource ?? options.regenerate
  if (replacement) {
    creatingSendSessionRef.current = true
    setConversationBusy(editingSource ? 'edit' : 'retry')
    try {
      const undo = await withdrawIntegration(
        user, activeSession, replacement.integrationId, replacement.remainingRounds, replacement.content, paths, uploadChecksums,
      )
      // A media turn's durable content already contains its old, route-specific asset notes.
      // Rebuild them from the verified uploads instead of replaying stale notes as user text.
      if (options.regenerate && !paths.length && undo.content?.length) content = undo.content
      historyUserMessages = undo.integration_count
      undoneRoundBaselineRef.current = { sessionId: activeSession, remainingRounds: historyUserMessages }
      updateChatRunItems(user, activeSession, (current: ChatItem[]) => dropLastLiveRound(current))
      await queryClient.invalidateQueries({ queryKey: ['history', user, activeSession] })
    } catch (error) {
      setRunErrorNoticeFor(user, activeSession, {
        id: eventId('run-error'),
        message: error instanceof Error ? error.message : tr('撤销最新一轮失败，请重试'),
      })
      return false
    } finally {
      creatingSendSessionRef.current = false
      setConversationBusy('')
    }
  }
  if (!replacement && providerSavePending()) return false
  const targetUser = user
  const finalDraftKey = chatDraftKey(user, activeSession)
  lastAttemptSessionRef.current = activeSession
  currentUserRef.current = targetUser
  currentLiveSessionRef.current = activeSession
  const runId = `run_${randomUUID().replaceAll('-', '')}`
  let activeRunIdForScope = runId
  beginChatRun(targetUser, activeSession, runId, historyUserMessages)
  setRunRetryNoticeFor(targetUser, activeSession, null)
  setRunErrorNoticeFor(targetUser, activeSession, null)
  if (editingSource) {
    useChatDraftStore.getState().replaceDraft(draftKey, editingSource.previousDraft)
  } else if (!options.preserveDraft) {
    setDraft('')
    if (uploadedFiles.length) {
      setPendingUploads((current: PendingUploadedFile[]) => removeSubmittedUploads(current, uploadedFiles))
    }
  }
  if (draftKey !== finalDraftKey) moveDraft(draftKey, finalDraftKey)
  setRunning(true, targetUser, activeSession, runId)
  setActiveRunId(runId, targetUser, activeSession)
  followOutputRef.current = true
  setShowFollowOutput(false)
  if (editingSource) setEditedSources((current: any) => new Set(current).add(editingSource.id))
  const displayedPrompt = prompt
  const userMessageId = options.userMessageId || eventId('user')
  const userItem: Extract<ChatItem, { kind: 'message' }> = {
    id: userMessageId,
    kind: 'message',
    role: 'user',
    integrationNumber: historyUserMessages + 1,
    content: displayedPrompt,
    attachments: uploadedFiles.map(pendingInputAttachment),
    ...(references.length ? { packageReferences: references } : {}),
    edited: Boolean(editingSource),
    originalContent: editingSource?.content,
  }
  updateChatRunItems(
    user,
    activeSession,
    (current: any) => prepareRunUserMessage(current, userItem, Boolean(options.internalNextTurn)),
  )
  const controller = new AbortController()
  setChatAbortController(controller, targetUser, activeSession, runId)
  let committed = false
  let restoreDraftAfterFailure = false
  let terminalReceived = false
  const deltaBatcher = createDeltaEventBatcher((events) => {
    updateChatRunItems(user, activeSession, (current: any) => (
      events.reduce((next, event) => reduceRunEvent(next, event), current)
    ))
  })
  try {
    await streamChat({
      user,
      sessionId: activeSession,
      clientId,
      prompt: content?.length ? '' : prompt,
      content,
      uploadedFiles: paths,
      uploadChecksums,
      ...(references.length ? { capabilityReferences: references.map(value => value.intent) } : {}),
      runId,
      signal: controller.signal,
      onReset: async snapshot => {
        deltaBatcher.flush()
        await restoreRunSnapshot(queryClient, snapshot, restoreChatRun, controller.signal)
      },
      onConnectionChange: connected => setRunErrorNoticeFor(targetUser, activeSession, connected
        ? null : { id: 'connection', message: '连接已断开，正在恢复后台运行进度…' }),
      onEvent: (event) => {
        if (event.type === 'context_window') {
          updateContextWindow(queryClient, targetUser, activeSession, event)
        }
        if (event.type === 'usage') {
          const rate = event.metadata?.session_cache_hit_rate
          if (rate === null || typeof rate === 'number') {
            const queryKey = ['overview', user, activeSession]
            void queryClient.cancelQueries({ queryKey, exact: true }, { revert: false })
            const updated = queryClient.setQueryData<OverviewResponse>(queryKey, (current) => current ? {
              ...current,
              context: { ...current.context, usage: { ...current.context.usage, cache_hit_rate: rate } },
            } : current)
            if (!updated) void queryClient.invalidateQueries({ queryKey, exact: true })
          }
        }
        recordCompression(queryClient, user, activeSession, event)
        if (event.type === 'retrying') {
          const failedAttempt = Math.max(1, Number(event.metadata?.failed_attempt || 1))
          const nextAttempt = Math.max(failedAttempt + 1, Number(event.metadata?.next_attempt || failedAttempt + 1))
          const maxAttempts = Math.max(nextAttempt, Number(event.metadata?.max_attempts || 6))
          const boundaryKey = Math.max(1, Number(event.metadata?.run_attempt || nextAttempt))
          // Apply deltas from the failed attempt before sealing it as a
          // snapshot. Otherwise a pending batch can be flushed after the
          // boundary and mix failed-attempt text with the next attempt.
          deltaBatcher.flush()
          setRunRetryNoticeFor(targetUser, activeSession, { failedAttempt, nextAttempt, maxAttempts })
          setRunErrorNoticeFor(targetUser, activeSession, null)
          updateChatRunItems(user, activeSession, (current: ChatItem[]) => event.metadata?.phase === 'provider'
            ? resetProviderResponseForRetry(current, event)
            : resetCurrentRoundItemsForRetry(current, failedAttempt, nextAttempt, boundaryKey))
          return
        }
        if (isProvisionalRunError(event)) return
        if (event.type === 'text_delta' || event.type === 'reasoning_delta') {
          setRunRetryNoticeFor(targetUser, activeSession, null)
          deltaBatcher.push(event)
          return
        }
        if (isRetryAttemptProgress(event)) setRunRetryNoticeFor(targetUser, activeSession, null)
        deltaBatcher.flush()
        if (event.type === 'done') {
          terminalReceived = true
          committed = event.metadata?.committed !== false
          restoreDraftAfterFailure = isFailedRunCompletion(event)
          setRunRetryNoticeFor(targetUser, activeSession, null)
          if (restoreDraftAfterFailure) {
            const failure = event.metadata?.failure && typeof event.metadata.failure === 'object'
              ? event.metadata.failure as Record<string, unknown>
              : undefined
            setRunErrorNoticeFor(targetUser, activeSession, {
              id: eventId('run-error'),
              message: tr('最终错误：{message}', { message: describeError(event.error?.code ?? failure?.code, String(event.error?.message || failure?.message || tr('智能体运行失败'))) }),
            })
          } else {
            setRunErrorNoticeFor(targetUser, activeSession, null)
          }
          playCompletionSoundOnce(runId, event)
          playFailureSoundOnce(runId, event)
        } else if (event.type === 'error') {
          terminalReceived = true
          committed = event.metadata?.committed !== false
          restoreDraftAfterFailure = true
          setRunRetryNoticeFor(targetUser, activeSession, null)
          setRunErrorNoticeFor(targetUser, activeSession, {
            id: eventId('run-error'),
            message: tr('最终错误：{message}', { message: describeError(event.error?.code, String(event.error?.message || tr('智能体运行失败'))) }),
          })
          playFailureSoundOnce(runId, event)
        }
        updateChatRunItems(user, activeSession, (current: any) => reduceRunEvent(current, event))
      },
    })
    deltaBatcher.flush()
    if (!terminalReceived) {
      terminalReceived = true
      restoreDraftAfterFailure = true
      const interruptionMessage = '响应流在终态事件到达前结束，未收到最终状态'
      const missingEvent: RunEvent = {
        type: 'error',
        error: { message: interruptionMessage, exception_type: 'MissingTerminalEvent' },
        metadata: { status: 'interrupted', terminal: false },
      }
      setRunRetryNoticeFor(targetUser, activeSession, null)
      setRunErrorNoticeFor(targetUser, activeSession, { id: eventId('run-error'), message: interruptionMessage })
      updateChatRunItems(user, activeSession, (current: any) => [
        ...finalizeCurrentRoundItems(current, {
          message: interruptionMessage,
          exception_type: 'MissingTerminalEvent',
        }),
        { id: eventId('error'), kind: 'error', content: interruptionMessage },
      ])
    }
    await refreshSessions()
    if (isCurrentConversation(targetUser, activeSession)) {
      locallyCommittedSessionRef.current = activeSession
    }
    if (
      committed
      && undoneRoundBaselineRef.current?.sessionId === activeSession
    ) undoneRoundBaselineRef.current = null
    if (committed) {
      refreshSessionSummary(queryClient, user, activeSession)
      await queryClient.invalidateQueries({ queryKey: ['history', user, activeSession] })
    }
    void queryClient.invalidateQueries({ queryKey: ['runtime-welcome-tokens', user] })
    await queryClient.invalidateQueries({ queryKey: ['tasks', user] })
    refreshOverview()
  } catch (error) {
    deltaBatcher.flush()
    if (error instanceof ChatRequestError && (error.code === 'credential_in_chat'
      || (references.length && error.status === 409)
      || (paths.length && [400, 404, 409].includes(error.status)))) {
      updateChatRunItems(user, activeSession, (current: ChatItem[]) => current.filter(item => item.id !== userMessageId))
      setRunErrorNoticeFor(targetUser, activeSession, { id: eventId('run-error'), message: error.message })
      if (references.length) void queryClient.invalidateQueries({ queryKey: packageReferencesKey(targetUser) })
      if (replacement || paths.length) {
        restoreDraftAfterFailure = true
      } else if (!options.preserveDraft) {
        const store = useChatDraftStore.getState()
        const current = store.drafts[finalDraftKey] ?? EMPTY_CHAT_DRAFT
        const combinedReferences = [...current.packageReferences, ...references.filter(reference =>
          !current.packageReferences.some(value => value.key === reference.key))]
        const conflictingLines = new Set(references.filter(reference =>
          current.packageReferences.some(value => value.key === reference.key)).map(reference => reference.line))
        const original = prompt.split('\n').filter(line => !conflictingLines.has(line.trim())).join('\n')
        store.setMessage(finalDraftKey, [current.text, original].filter(Boolean).join('\n'), combinedReferences)
      }
      return false
    }
    const aborted = (error as Error).name === 'AbortError'
    const missingTerminal = error instanceof ApiError && error.code === 'missing_terminal'
    const message = missingTerminal
      ? '响应流在终态事件到达前结束，未收到最终状态'
      : error instanceof Error ? error.message : '聊天失败'
    const interruptionMessage = missingTerminal
      ? message
      : '响应连接已中断，未收到最终状态'
    if (aborted) {
      setRunRetryNoticeFor(targetUser, activeSession, null)
      setRunErrorNoticeFor(targetUser, activeSession, null)
    }
    if (!terminalReceived) {
      updateChatRunItems(user, activeSession, (current: any) => {
        const finalized = finalizeCurrentRoundItems(current, {
          message: aborted
            ? '当前响应连接已中断'
            : interruptionMessage,
          exception_type: aborted
            ? 'ClientStreamAborted'
            : missingTerminal ? 'MissingTerminalEvent' : 'ClientStreamInterrupted',
          ...(aborted ? { cancelled: true } : {}),
        })
        return aborted
          ? finalized
          : [...finalized, { id: eventId('error'), kind: 'error', content: interruptionMessage }]
      })
    }
    if (!aborted && !terminalReceived) {
      setRunRetryNoticeFor(targetUser, activeSession, null)
      setRunErrorNoticeFor(targetUser, activeSession, { id: eventId('run-error'), message: interruptionMessage })
    }
    if (!terminalReceived && !aborted) {
      restoreDraftAfterFailure = true
    }
  } finally {
    deltaBatcher.dispose()
    if (restoreDraftAfterFailure && (options.regenerate || (!options.preserveDraft && promptOverride === undefined))) {
      const store = useChatDraftStore.getState()
      const current = store.drafts[finalDraftKey] ?? EMPTY_CHAT_DRAFT
      // Never mix a failed turn with a pre-existing draft or a newly composed follow-up.
      if (!current.text && !current.pendingUploads.length && !current.uploading && !current.editingSource) {
        store.replaceDraft(finalDraftKey, {
          ...EMPTY_CHAT_DRAFT, text: prompt, packageReferences: references, pendingUploads: uploadedFiles,
        })
      }
    }
    finishChatRun(targetUser, activeSession, committed, activeRunIdForScope)
    setChatAbortController(null, targetUser, activeSession, activeRunIdForScope)
    setStopping(false, targetUser, activeSession, activeRunIdForScope)
    setRunning(false, targetUser, activeSession, activeRunIdForScope)
  }
  return committed
}
}

export interface PlanWorkflowDependencies {
  user: string
  running: boolean
  sessionId: string
  clientId: string
  persistedUserMessages: number
  planMutationNotices: Record<string, string>
  lastAttemptSessionRef: MutableValue<string>
  currentUserRef: MutableValue<string>
  currentLiveSessionRef: MutableValue<string>
  followOutputRef: MutableValue<boolean>
  locallyCommittedSessionRef: MutableValue<string>
  queryClient: QueryClient
  setLiveItems: AnyFn
  setPlanOverrides: AnyFn
  setPlanMutationNotices: AnyFn
  beginChatRun: AnyFn
  restoreChatRun: ShellOutletContext['restoreChatRun']
  setRunRetryNoticeFor: AnyFn
  setRunErrorNoticeFor: AnyFn
  updateChatRunItems: AnyFn
  setRunning: AnyFn
  setActiveRunId: AnyFn
  setShowFollowOutput: AnyFn
  setChatAbortController: AnyFn
  playCompletionSoundOnce: AnyFn
  playFailureSoundOnce: AnyFn
  refreshSessions: AnyFn
  isCurrentConversation: AnyFn
  setSessionId: AnyFn
  refreshOverview: AnyFn
  finishChatRun: AnyFn
  setStopping: AnyFn
  setCollapsedPlans: AnyFn
  navigate: AnyFn
}

export function createPlanWorkflow(dependencies: PlanWorkflowDependencies) {
  const {
    user, running, sessionId, clientId, persistedUserMessages, planMutationNotices,
    lastAttemptSessionRef, currentUserRef, currentLiveSessionRef, followOutputRef,
    locallyCommittedSessionRef, queryClient, setLiveItems, setPlanOverrides,
    setPlanMutationNotices, beginChatRun, restoreChatRun, setRunRetryNoticeFor, setRunErrorNoticeFor,
    updateChatRunItems, setRunning, setActiveRunId, setShowFollowOutput,
    setChatAbortController, playCompletionSoundOnce, playFailureSoundOnce,
    refreshSessions, isCurrentConversation, setSessionId, refreshOverview,
    finishChatRun, setStopping, setCollapsedPlans, navigate,
  } = dependencies

const commandPlanStatus = async (plan: PlanSummary, action: 'pause' | 'cancel') => {
  try {
    const response = await commandPlan(
      user,
      plan.plan_id,
      action,
      plan.session_id,
      plan.source || 'web',
    )
    const updated = extractPlanSummary(response.plan)
    if (updated) setPlanOverrides((current: any) => ({ ...current, [updated.plan_id]: updated }))
    await queryClient.invalidateQueries({ queryKey: ['tasks', user] })
  } catch (error) {
    setLiveItems((current: any) => [...current, { id: eventId('error'), kind: 'error', content: error instanceof Error ? error.message : '任务计划更新失败' }])
  }
}

const retryFailedPlanStep = async (plan: PlanSummary, stepId: string) => {
  try {
    const response = await retryPlanStep(user, plan.plan_id, stepId, plan.revision, plan.session_id)
    const updated = extractPlanSummary(response.plan)
    if (updated) setPlanOverrides((current: any) => ({ ...current, [updated.plan_id]: updated }))
    setPlanMutationNotices((current: any) => ({
      ...current,
      [plan.plan_id]: response.activated
        ? '失败步骤已重置，计划已自动恢复执行。'
        : response.reason === 'fix_incomplete'
          ? '当前步骤已重置，仍有其他失败步骤需要修正。'
          : '失败步骤已重置，计划等待继续。',
    }))
    await queryClient.invalidateQueries({ queryKey: ['tasks', user] })
  } catch (error) {
    setLiveItems((current: any) => [...current, { id: eventId('error'), kind: 'error', content: error instanceof Error ? error.message : '任务计划步骤重试失败' }])
  }
}

const executePlan = async (plan: PlanSummary) => {
  if (!user || running) return
  const activeSession = plan.session_id || sessionId || createSessionId()
  const targetUser = user
  lastAttemptSessionRef.current = activeSession
  currentUserRef.current = targetUser
  currentLiveSessionRef.current = activeSession
  const runId = `run_${randomUUID().replaceAll('-', '')}`
  const historyUserMessages = activeSession === sessionId ? persistedUserMessages : 0
  beginChatRun(targetUser, activeSession, runId, historyUserMessages)
  if (!sessionId) setSessionId(activeSession)
  setRunRetryNoticeFor(targetUser, activeSession, null)
  setRunErrorNoticeFor(targetUser, activeSession, null)
  updateChatRunItems(targetUser, activeSession, (current: any) => [
    ...current,
    { id: eventId('plan_execution'), kind: 'execution_marker', planId: plan.plan_id,
      integrationNumber: historyUserMessages + 1 },
  ])
  setPlanOverrides((current: any) => ({
    ...current,
    [plan.plan_id]: { ...plan, status: 'running', revision: plan.revision + 1 },
  }))
  setRunning(true, targetUser, activeSession, runId)
  setActiveRunId(runId, targetUser, activeSession)
  followOutputRef.current = true
  setShowFollowOutput(false)
  const controller = new AbortController()
  setChatAbortController(controller, targetUser, activeSession, runId)
  let committed = false
  let refreshedRunningPlan = false
  let terminalReceived = false
  const deltaBatcher = createDeltaEventBatcher((events) => {
    updateChatRunItems(user, activeSession, (current: any) => (
      events.reduce((next, event) => reduceRunEvent(next, event), current)
    ))
  })
  try {
    await streamChat({
      user,
      sessionId: activeSession,
      clientId,
      prompt: '',
      planId: plan.plan_id,
      runId,
      signal: controller.signal,
      onReset: async snapshot => {
        deltaBatcher.flush()
        await restoreRunSnapshot(queryClient, snapshot, restoreChatRun, controller.signal)
      },
      onConnectionChange: connected => setRunErrorNoticeFor(targetUser, activeSession, connected
        ? null : { id: 'connection', message: '连接已断开，正在恢复后台运行进度…' }),
      onEvent: (event) => {
        recordCompression(queryClient, user, activeSession, event)
        if (event.type === 'context_window') updateContextWindow(queryClient, user, activeSession, event)
        if (!refreshedRunningPlan) {
          refreshedRunningPlan = true
          void queryClient.invalidateQueries({ queryKey: ['tasks', user] })
        }
        if (event.type === 'retrying') {
          const failedAttempt = Math.max(1, Number(event.metadata?.failed_attempt || 1))
          const nextAttempt = Math.max(failedAttempt + 1, Number(event.metadata?.next_attempt || failedAttempt + 1))
          const maxAttempts = Math.max(nextAttempt, Number(event.metadata?.max_attempts || 6))
          const boundaryKey = Math.max(1, Number(event.metadata?.run_attempt || nextAttempt))
          // Keep the retry boundary ordered with the buffered failed-attempt
          // deltas so they cannot be applied after the snapshot is sealed.
          deltaBatcher.flush()
          setRunRetryNoticeFor(targetUser, activeSession, { failedAttempt, nextAttempt, maxAttempts })
          setRunErrorNoticeFor(targetUser, activeSession, null)
          updateChatRunItems(user, activeSession, (current: ChatItem[]) => event.metadata?.phase === 'provider'
            ? resetProviderResponseForRetry(current, event)
            : resetCurrentRoundItemsForRetry(current, failedAttempt, nextAttempt, boundaryKey))
          return
        }
        if (isProvisionalRunError(event)) return
        if (event.type === 'text_delta' || event.type === 'reasoning_delta') {
          setRunRetryNoticeFor(targetUser, activeSession, null)
          deltaBatcher.push(event)
          return
        }
        if (isRetryAttemptProgress(event)) setRunRetryNoticeFor(targetUser, activeSession, null)
        deltaBatcher.flush()
        if (event.type === 'done') {
          terminalReceived = true
          committed = event.metadata?.committed !== false
          setRunRetryNoticeFor(targetUser, activeSession, null)
          if (isFailedRunCompletion(event)) {
            const failure = event.metadata?.failure && typeof event.metadata.failure === 'object'
              ? event.metadata.failure as Record<string, unknown>
              : undefined
            setRunErrorNoticeFor(targetUser, activeSession, { id: eventId('run-error'), message: tr('最终错误：{message}', { message: describeError(event.error?.code ?? failure?.code, String(event.error?.message || failure?.message || tr('任务计划执行失败'))) }) })
          } else {
            setRunErrorNoticeFor(targetUser, activeSession, null)
          }
          playCompletionSoundOnce(runId, event)
          playFailureSoundOnce(runId, event)
        } else if (event.type === 'error') {
          terminalReceived = true
          committed = event.metadata?.committed !== false
          setRunRetryNoticeFor(targetUser, activeSession, null)
          setRunErrorNoticeFor(targetUser, activeSession, { id: eventId('run-error'), message: tr('最终错误：{message}', { message: describeError(event.error?.code, String(event.error?.message || tr('任务计划执行失败'))) }) })
          playFailureSoundOnce(runId, event)
        }
        const updated = event.type === 'tool_call_result' ? extractPlanSummary(event.result) : null
        if (updated) setPlanOverrides((current: any) => ({ ...current, [updated.plan_id]: updated }))
        updateChatRunItems(user, activeSession, (current: any) => reduceRunEvent(current, event))
      },
    })
    deltaBatcher.flush()
    if (!terminalReceived) {
      terminalReceived = true
      const interruptionMessage = '任务计划响应流在终态事件到达前结束，未收到最终状态'
      const missingEvent: RunEvent = {
        type: 'error',
        error: { message: interruptionMessage, exception_type: 'MissingTerminalEvent' },
        metadata: { status: 'interrupted', terminal: false },
      }
      setRunRetryNoticeFor(targetUser, activeSession, null)
      setRunErrorNoticeFor(targetUser, activeSession, { id: eventId('run-error'), message: interruptionMessage })
      updateChatRunItems(user, activeSession, (current: any) => [
        ...finalizeCurrentRoundItems(current, {
          message: interruptionMessage,
          exception_type: 'MissingTerminalEvent',
        }),
        { id: eventId('error'), kind: 'error', content: interruptionMessage },
      ])
    }
    await refreshSessions()
    if (!sessionId && isCurrentConversation(targetUser, activeSession)) {
      locallyCommittedSessionRef.current = activeSession
      setSessionId(activeSession)
    }
    if (committed) {
      refreshSessionSummary(queryClient, user, activeSession)
      await queryClient.invalidateQueries({ queryKey: ['history', user, activeSession] })
    }
    void queryClient.invalidateQueries({ queryKey: ['runtime-welcome-tokens', user] })
    await queryClient.invalidateQueries({ queryKey: ['tasks', user] })
    refreshOverview()
  } catch (error) {
    deltaBatcher.flush()
    const aborted = (error as Error).name === 'AbortError'
    const missingTerminal = error instanceof ApiError && error.code === 'missing_terminal'
    const message = missingTerminal
      ? '任务计划响应流在终态事件到达前结束，未收到最终状态'
      : error instanceof Error ? error.message : '任务计划执行失败'
    const interruptionMessage = missingTerminal
      ? message
      : '任务计划响应连接已中断，未收到最终状态'
    if (aborted) {
      setRunRetryNoticeFor(targetUser, activeSession, null)
      setRunErrorNoticeFor(targetUser, activeSession, null)
    }
    if (!terminalReceived) {
      updateChatRunItems(user, activeSession, (current: any) => {
        const finalized = finalizeCurrentRoundItems(current, {
          message: aborted
            ? '任务计划响应连接已中断'
            : interruptionMessage,
          exception_type: aborted
            ? 'ClientStreamAborted'
            : missingTerminal ? 'MissingTerminalEvent' : 'ClientStreamInterrupted',
          ...(aborted ? { cancelled: true } : {}),
        })
        return aborted
          ? finalized
          : [...finalized, { id: eventId('error'), kind: 'error', content: interruptionMessage }]
      })
    }
    if (!aborted && !terminalReceived) {
      setRunRetryNoticeFor(targetUser, activeSession, null)
      setRunErrorNoticeFor(targetUser, activeSession, { id: eventId('run-error'), message: interruptionMessage })
    }
    await queryClient.invalidateQueries({ queryKey: ['tasks', user] })
  } finally {
    deltaBatcher.dispose()
    finishChatRun(targetUser, activeSession, committed, runId)
    setChatAbortController(null, targetUser, activeSession, runId)
    setStopping(false, targetUser, activeSession, runId)
    setRunning(false, targetUser, activeSession, runId)
  }
}

const planActions = (plan: PlanSummary) => ({
  onToggleCollapse: () => setCollapsedPlans((current: any) => { const next = new Set(current); if (next.has(plan.plan_id)) next.delete(plan.plan_id); else next.add(plan.plan_id); return next }),
  onReject: () => void commandPlanStatus(plan, 'cancel'),
  onModify: () => navigate(`/tasks?user=${encodeURIComponent(user)}`),
  onApprove: () => void executePlan(plan),
  onPause: () => void commandPlanStatus(plan, 'pause'),
  onRetry: () => void executePlan(plan),
  onRetryStep: (stepId: string) => void retryFailedPlanStep(plan, stepId),
  activationNotice: planMutationNotices[plan.plan_id],
})

  return { commandPlanStatus, planActions }
}
