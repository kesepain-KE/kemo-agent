import { useChatReadingPosition } from './useChatReadingPosition'
import { innerScrollConsumesWheel, useBottomFollow } from './useBottomFollow'
import { Fragment, Suspense, lazy, type MouseEvent, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { useIsMutating, useQuery, useQueryClient } from '@tanstack/react-query'
import { copyFeedbackDuration } from '../utils/copyFeedback'
import {
  Check,
  ChevronDown,
  ListChecks,
  Copy,
  Download,
  File as FileIcon,
  FileX2,
  Image as ImageIcon,
  Music2,
  Pencil,
  RotateCcw,
  Trash2,
  UserRound,
  Video,
  Workflow,
  X,
} from 'lucide-react'
import { useNavigate, useOutletContext, useSearchParams } from 'react-router-dom'
import { ApiError, cancelRun, closeSession, commandPlan, compressSession, deleteSession, getExpands, getKnowledge, getRuntimeStatus, getSkills, getTasks, getUserArtifactUrl, getUserAttachmentThumbnailUrl, getUserFileDownloadUrl, getUserFilePreviewUrl, retryPlanStep, stopSessionExecution, streamChat, submitGuidance } from '../api/client'
import { uploadBatch } from './chatUploads'
import { AgentComposer } from '../components/AgentComposer'
import { GlobalConfirmDialog } from '../components/GlobalConfirmDialog'
import { buildCapabilityReferenceItems, capabilityReferencePrompt, capabilityReferenceMarker, packageReferenceDraft, packageReferenceMarker, withPackageReferenceLines } from '../components/capabilityReferences'
import { getPackageReferences, marketKey, packageReferencesKey, previewMaterialization, type PackageReference, type Preview, type ReferenceCandidate } from '../market/api'
import { InstallDialog } from '../market/InstallDialog'
import { knowledgeReferencePrompt } from '../components/knowledgeReferences'
import { CONVERSATION_COMMAND_EVENT, chatRunKey, type ChatItemsUpdater, type ConversationCommandAction, type PendingNextTurnMessage, type ShellOutletContext } from '../components/AppShell'
import { PlainTextMessage } from '../components/Chat/PlainTextMessage'
import { CapabilityReferenceDrawer, type CapabilityReferenceItem } from '../components/CapabilityReferenceDrawer'
import { KnowledgeReferenceDrawer } from '../components/KnowledgeReferenceDrawer'
import { formatBytes, formatDateTime, statusLabel } from '../components/ModuleUi'
import type { ScheduledTaskItem } from '../components/RecentActivityCard'
import { ReasoningTrace, ToolCallCard, UsageCard } from '../components/RunEventCards'
import { TaskPlanBubble, taskPlanFromSummary } from '../components/TaskPlanBubble'
import { useRunTodo } from '../components/RunTodoCard'
import { UserMessageNavigator, type UserMessageMarker } from '../components/UserMessageNavigator'
import type { ChatItem, HistoryResponse, CronTaskSummary, GuidanceMode, InputAttachment, KnowledgeDocumentSummary, MediaArtifact, PlanSummary, RunEvent } from '../types/api'
import { copyText } from '../utils/clipboard'
import { playUserCompletionSound, playUserFailureSound } from '../utils/completionSound'
import { randomUUID } from '../randomId'
import { t , useLanguage } from '../i18n'
import { chatDraftKey, EMPTY_CHAT_DRAFT, uploadFromAttachment, useChatDraftStore, type PendingUploadedFile } from '../store/chatDrafts'
import { useCompressionStatus } from '../store/compressionStatus'
import { refreshSessionSummary } from '../api/sessionSummary'
import { useScratchSender } from '../store/scratchNotes'
import { mergeHistoryAndLiveItems, shouldPrefetchEarlierHistory } from './chatHistory'
import { useChatHistory, type HistoryDirection } from './useChatHistory'
import {
  archiveTerminalPlansInConversation,
  buildHistoryItems,
  buildUserMessageMarkers,
  createDeltaEventBatcher,
  executeStopRequest,
  extractPlanSummary,
  finalizeCurrentRoundItems,
  groupConversationItems,
  isNearScrollBottom,
  isProvisionalRunError,
  isRetryAttemptProgress,
  mergeHistoryPages,
  partitionAssistantTurnItems,
  prepareRunUserMessage,
  reduceRunEvent,
  resetCurrentRoundItemsForRetry,
  resolveHistoryUserMessages,
  selectDockedPlan,
} from './chatState'
export {
  archiveTerminalPlansInConversation,
  buildHistoryItems,
  buildUserMessageMarkers,
  createDeltaEventBatcher,
  dropLastLiveRound,
  executeStopRequest,
  groupConversationItems,
  isNearScrollBottom,
  mergeHistoryPages,
  partitionAssistantTurnItems,
  prepareRunUserMessage,
  reduceRunEvent,
  resetCurrentRoundItemsForRetry,
  resolveHistoryUserMessages,
  selectDockedPlan,
  extractPlanSummary,
  finalizeCurrentRoundItems,
  isRetryAttemptProgress,
} from './chatState'

export type { PendingUploadedFile } from '../store/chatDrafts'
import {
  createSessionId,
  EMPTY_CHAT_ITEMS,
  eventId,
  isFailedRunCompletion,
  pendingInputAttachment,
  removeSubmittedUploads,
  shouldPlayCompletionSound,
  type RunErrorNotice,
  type RunRetryNotice,
} from './chatRunSupport'
export { isFailedRunCompletion, isSuccessfulRunCompletion, removeSubmittedUploads } from './chatRunSupport'
import {
  buildScheduledTaskItems,
  buildSenseDataItems,
  greetingLabel,
  GuidanceMessage,
  MediaArtifactCard,
  PendingAttachmentTray,
  TaskPlanRecord,
  UserAttachmentCard,
  UserMessageAvatar,
  type GuidanceDisplayItem,
  type GuidanceItem,
} from './chatPresentation'
export { buildScheduledTaskItems, buildSenseDataItems, formatSenseUpdateInterval, mediaArtifactUrl } from './chatPresentation'
import { createPlanWorkflow, createSendHandler } from './chatWorkflows'
import { providerSaveFilter } from '../providerConfigSave'
import { useOutputMotion } from '../hooks/useOutputMotion'
import { ChatPageView } from './ChatPageView'

const MarkdownMessage = lazy(async () => ({
  default: (await import('../components/Chat/MarkdownMessage')).MarkdownMessage,
}))

const USER_MESSAGE_NOT_FOUND = '这条发言已不在当前对话中，请刷新后重试。'

function captureHistoryScroll(element: HTMLDivElement) {
  const bounds = element.getBoundingClientRect()
  const anchor = Array.from(element.querySelectorAll<HTMLElement>(
    '.msg.is-user, .assistant-response, .tool-call, .trace, .guidance-message',
  )).find((candidate) => {
    const rect = candidate.getBoundingClientRect()
    return rect.height > 0 && rect.bottom > bounds.top && rect.top < bounds.bottom
  }) ?? null
  return {
    scrollHeight: element.scrollHeight, scrollTop: element.scrollTop,
    anchor, anchorTop: anchor?.getBoundingClientRect().top ?? 0,
  }
}

export function ChatPage() {
  useLanguage()
  const { firstVisit, isMember, followLatest = true, setFollowLatest, reasoningControl, sessionReady, sessionReadable, persistedRunStatus, persistedExecution, refreshChatRun, runStatusChecking } = useOutletContext<ShellOutletContext>()
  const { user, userAvatarUrl, sessionId, clientId, chatRunning: chatRunningForSession, chatStopping: stopping, setChatRunning: setRunning, setChatStopping: setStopping, chatRunId: activeRunId, chatRunSessionId, chatRunToken, setChatRunId: setActiveRunId, setChatAbortController, abortChatRun, chatRuns, beginChatRun, updateChatRunItems, queueNextTurnMessage, setNextTurnMessageStatus, removeNextTurnMessage, finishChatRun, clearChatRun, restoreChatRun, setSessionId, detachSession, notifySessionDeleted, sessions, refreshSessions, createNewSession, overview, refreshOverview } = useOutletContext<ShellOutletContext>()
  // AppShell resolves controls for the displayed conversation.  Keep the
  // session check as a defensive guard for an in-flight route transition.
  const running = Boolean(
    chatRunningForSession
    && chatRunSessionId
    && (!sessionId || chatRunSessionId === sessionId),
  )
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const queryClient = useQueryClient()
  const providerConfigSaving = useIsMutating(providerSaveFilter(user)) > 0
  const draftKey = chatDraftKey(user, sessionId)
  const executionPending = persistedRunStatus === 'active' || persistedRunStatus === 'result_pending'
    || persistedRunStatus === 'owner_unknown'
  const sessionWritable = !sessionId || (sessionReady !== false && !executionPending)
  const draftSnapshot = useChatDraftStore((state) => state.drafts[draftKey] ?? EMPTY_CHAT_DRAFT)
  const setDraftText = useChatDraftStore((state) => state.setText)
  const setDraftUploads = useChatDraftStore((state) => state.setPendingUploads)
  const setDraftUploadFeedback = useChatDraftStore((state) => state.setUploadFeedback)
  const setDraftUploading = useChatDraftStore((state) => state.setUploading)
  const moveDraft = useChatDraftStore((state) => state.moveDraft)
  const clearDraft = useChatDraftStore((state) => state.clearDraft)
  const { text: draft, packageReferences, uploadFeedback, pendingUploads, uploading } = draftSnapshot
  const setDraft = useCallback((value: string | ((current: string) => string)) => setDraftText(draftKey, value), [draftKey, setDraftText])
  const setUploadFeedback = (value: typeof uploadFeedback) => setDraftUploadFeedback(draftKey, value)
  const setPendingUploads = (value: PendingUploadedFile[] | ((current: PendingUploadedFile[]) => PendingUploadedFile[])) => setDraftUploads(draftKey, value)
  const editingSource = draftSnapshot.editingSource ?? null
  const [editedSources, setEditedSources] = useState<Set<string>>(() => new Set())
  const [copiedItem, setCopiedItem] = useState('')
  const copyTimer = useRef<number | undefined>(undefined)
  useEffect(() => () => window.clearTimeout(copyTimer.current), [])
  const [knowledgeDrawerOpen, setKnowledgeDrawerOpen] = useState(false)
  const [capabilityDrawerOpen, setCapabilityDrawerOpen] = useState(false)
  const [packagePreview, setPackagePreview] = useState<{ user: string; preview: Preview } | null>(null)
  const [conversationBusy, setConversationBusy] = useState<ConversationCommandAction | 'edit' | ''>('')
  const [conversationFeedback, setConversationFeedback] = useState<{
    tone: 'success' | 'error'; text: string; retryScope?: string
  } | null>(null)
  const [clearTarget, setClearTarget] = useState<{ user: string; sessionId: string; committed: boolean } | null>(null)
  const [clearPending, setClearPending] = useState(false)
  const [clearError, setClearError] = useState('')
  const clearExecutingRef = useRef(false)
  const saveExecutingRef = useRef(false)
  const newExecutingRef = useRef(false)
  const tasksHistoryScopeRef = useRef('')
  const clearRemovedRef = useRef(false)
  const [activeTaskOpen, setActiveTaskOpen] = useState(false)
  const [collapsedPlans, setCollapsedPlans] = useState<Set<string>>(() => new Set())
  const [planOverrides, setPlanOverrides] = useState<Record<string, PlanSummary>>({})
  const [planMutationNotices, setPlanMutationNotices] = useState<Record<string, string>>({})
  const [runRetryNotice, setRunRetryNotice] = useState<RunRetryNotice | null>(null)
  const [runErrorNotice, setRunErrorNotice] = useState<RunErrorNotice | null>(null)
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const taskPlanDockRef = useRef<HTMLDivElement | null>(null)
  const followOutputRef = useRef(followLatest)
  const stopFollowing = useCallback(() => {
    if (!followOutputRef.current) return
    followOutputRef.current = false
    setFollowLatest?.(false)
  }, [setFollowLatest])
  const lastScrollTopRef = useRef(0)
  const historyLoadRef = useRef<{
    pageCount: number; snapshot: ReturnType<typeof captureHistoryScroll>
    pages?: HistoryResponse[]; direction: HistoryDirection
  } | null>(null)
  const [navigationTarget, setNavigationTarget] = useState<{ id: string; offset?: number } | null>(null)
  const navigationTargetRef = useRef(navigationTarget)
  const followReveal = useCallback(() => {
    const element = scrollRef.current
    if (element && followOutputRef.current && !historyLoadRef.current) {
      element.scrollTop = element.scrollHeight
      lastScrollTopRef.current = element.scrollTop
    }
  }, [])
  const finishMessageNavigation = useCallback((error?: string) => {
    navigationTargetRef.current = null
    setNavigationTarget(null)
    if (error) setConversationFeedback({ tone: 'error', text: `消息定位失败：${error}` })
  }, [])
  const completionSoundRunIdsRef = useRef(new Set<string>())
  const failureSoundRunIdsRef = useRef(new Set<string>())
  const consumingNextTurnRef = useRef(false)
  const creatingSendSessionRef = useRef(false)
  const guidingFollowUpsRef = useRef(new Set<string>())
  const { reorderNextTurnMessages } = useOutletContext<ShellOutletContext>()
  const locallyCommittedSessionRef = useRef('')
  const undoneRoundBaselineRef = useRef<{
    sessionId: string
    remainingRounds: number
  } | null>(null)
  const lastAttemptSessionRef = useRef(sessionId)
  const conversationKeyRef = useRef(`${user}\u0000${sessionId}`)
  const liveSessionId = running && chatRunSessionId
    ? chatRunSessionId
    : sessionId || lastAttemptSessionRef.current || chatRunSessionId
  const liveRun = liveSessionId ? chatRuns[chatRunKey(user, liveSessionId)] : undefined
  const effectiveRunId = activeRunId || liveRun?.runId || ''
  const liveItems = liveRun?.items ?? EMPTY_CHAT_ITEMS
  const stopScope = `${user}\u0000${liveSessionId}`
  const [stopNotice, setStopNotice] = useState<{
    key: string
    phase: 'requesting' | 'requested' | 'stopped' | 'unknown'
    text: string
  } | null>(null)
  useEffect(() => {
    setStopNotice(current => current && current.key !== stopScope ? null : current)
  }, [stopScope])
  useEffect(() => {
    if (!stopScope) return
    setStopNotice(current => {
      if (running) {
        if (stopping) {
          if (current?.key === stopScope
            && (current.phase === 'requesting' || current.phase === 'requested')) return current
          return { key: stopScope, phase: 'requested', text: '已请求停止，等待后台确认…' }
        }
        if (current?.key === stopScope && current.phase === 'stopped') {
          return null
        }
        return current
      }
      if (current?.key === stopScope
        && (current.phase === 'requesting' || current.phase === 'requested' || current.phase === 'unknown')) {
        return { key: stopScope, phase: 'stopped', text: '已停止（后台已确认）' }
      }
      return current
    })
  }, [running, stopping, stopScope])
  const durableScope = `${user}\u0000${sessionId || liveSessionId}`
  const durableShells = persistedExecution?.shells ?? []
  const canForceStop = !running && Boolean(persistedExecution) && persistedRunStatus !== 'interrupted'
    && durableShells.some((shell) => shell.stoppable)
  const persistedShellRequested = durableShells.some((shell) => shell.requested && !shell.confirmed)
  const durableShellReason = durableShells.some((shell) => !shell.confirmed && shell.reason === 'owner_unknown')
    ? '仍有归属不明的后台 Shell 依赖，暂时不能继续发送消息。'
    : durableShells.some((shell) => !shell.confirmed
      && (shell.reason === 'identity_unknown' || shell.reason === 'execution_exit_unverified'))
      ? '后台 Shell 退出尚未确认，暂时不能继续发送消息。'
      : ''
  const [forceStop, setForceStop] = useState<{
    key: string
    phase: 'requesting' | 'requested' | 'stopped' | 'unknown'
    text: string
  } | null>(null)
  const forceStopPendingRef = useRef('')
  useEffect(() => {
    setForceStop(current => current && current.key !== durableScope ? null : current)
  }, [durableScope])
  const forceStopNotice = forceStop?.key === durableScope
    ? forceStop
    : persistedShellRequested
      ? { key: durableScope, phase: 'requested' as const, text: '已请求停止，等待后台确认…' }
      : null
  const currentUserRef = useRef(user)
  const currentLiveSessionRef = useRef(liveSessionId)
  currentUserRef.current = user
  currentLiveSessionRef.current = liveSessionId
  const isCurrentConversation = (targetUser: string, targetSession: string) => (
    currentUserRef.current === targetUser
    && currentLiveSessionRef.current === targetSession
  )
  const setRunRetryNoticeFor = (targetUser: string, targetSession: string, value: RunRetryNotice | null) => {
    if (isCurrentConversation(targetUser, targetSession)) setRunRetryNotice(value)
  }
  const setRunErrorNoticeFor = (targetUser: string, targetSession: string, value: RunErrorNotice | null) => {
    if (isCurrentConversation(targetUser, targetSession)) setRunErrorNotice(value)
  }

  const playCompletionSoundOnce = (completedRunId: string, event: RunEvent) => {
    if (!shouldPlayCompletionSound(event)) return
    const played = completionSoundRunIdsRef.current
    if (played.has(completedRunId)) return
    if (played.size >= 100) played.clear()
    played.add(completedRunId)
    void playUserCompletionSound(user)
  }
  const playFailureSoundOnce = (failedRunId: string, event: RunEvent) => {
    if (!isFailedRunCompletion(event)) return
    const played = failureSoundRunIdsRef.current
    if (played.has(failedRunId)) return
    if (played.size >= 100) played.clear()
    played.add(failedRunId)
    void playUserFailureSound(user)
  }
  const setLiveItems = (updater: ChatItemsUpdater) => {
    if (liveSessionId) updateChatRunItems(user, liveSessionId, updater)
  }
  const hasCommitted = useMemo(() => {
    if (!sessionId) return false
    return sessionReady || sessionId === locallyCommittedSessionRef.current
      || sessions.some((session) => session.session_id === sessionId)
  }, [sessionId, sessionReady, sessions])
  const historyBefore = liveRun?.historyBefore
  const historyScope = JSON.stringify([user, sessionId, historyBefore])
  const historyQuery = useChatHistory(
    user, sessionId, Boolean(user && sessionId && (hasCommitted || sessionReadable)),
    historyBefore,
  )
  const { board: todoBoard, error: todoError } = useRunTodo(
    user, sessionId || (running ? liveSessionId : ''), running, effectiveRunId, historyQuery.dataUpdatedAt,
  )
  const { fetchNextPage, hasNextPage, isFetching, isFetchingNextPage } = historyQuery
  const { pages: historyPages, windowed, hasNewer, readRange, resetRange } = historyQuery
  const historyPageCount = historyPages?.length ?? 0
  const userIndex = historyQuery.data?.pages[0]?.user_messages
  const tasksQuery = useQuery({
    queryKey: ['tasks', user, sessionId],
    queryFn: ({ signal }) => getTasks(user, sessionId, signal),
    enabled: Boolean(user && sessionId),
    refetchInterval: (query) => {
      const plans = query.state.data?.plans ?? []
      if (plans.some((plan) => ['approved', 'running'].includes(plan.status))) return 1200
      const deadline = Math.min(...plans.flatMap(plan => plan.status === 'pending' && plan.approval_deadline ? [plan.approval_deadline] : []))
      return Number.isFinite(deadline) ? Math.max(5000, deadline * 1000 - Date.now()) : false
    },
  })
  const runtimeTokensQuery = useQuery({
    queryKey: ['runtime-welcome-tokens', user, new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Shanghai' })],
    queryFn: ({ signal }) => getRuntimeStatus(user, '', ['tokens'], signal),
    enabled: Boolean(!isMember && user && sessionId),
    staleTime: 30_000,
  })
  useEffect(() => {
    if (!sessionId || !tasksQuery.dataUpdatedAt) return
    const scope = chatDraftKey(user, sessionId)
    if (tasksHistoryScopeRef.current !== scope) {
      tasksHistoryScopeRef.current = scope
      // A truly new/empty plan list cannot have committed a background step.
      // Existing plans still need reconciliation if one completed during load.
      if (!tasksQuery.data?.plans.length) return
    }
    void queryClient.invalidateQueries({ queryKey: ['history', user, sessionId] })
  }, [queryClient, sessionId, tasksQuery.dataUpdatedAt, tasksQuery.data?.plans.length, user])
  const knowledgeQuery = useQuery({
    queryKey: ['knowledge', user],
    queryFn: ({ signal }) => getKnowledge(user, signal),
    enabled: Boolean(user && knowledgeDrawerOpen),
  })
  const expandsQuery = useQuery({
    queryKey: ['expands', user],
    queryFn: ({ signal }) => getExpands(user, signal, false),
    enabled: Boolean(user && capabilityDrawerOpen),
    staleTime: 30_000,
  })
  const skillsQuery = useQuery({
    queryKey: ['skills', user],
    queryFn: ({ signal }) => getSkills(user, signal),
    enabled: Boolean(user && capabilityDrawerOpen),
    staleTime: 30_000,
  })
  const packagesQuery = useQuery({
    queryKey: packageReferencesKey(user),
    queryFn: ({ signal }) => getPackageReferences(user, signal),
    enabled: Boolean(user && capabilityDrawerOpen),
    retry: false,
  })
  const capabilityItems = useMemo(
    () => buildCapabilityReferenceItems(expandsQuery.data, skillsQuery.data),
    [expandsQuery.data, skillsQuery.data],
  )

  const historyData = useMemo(
    () => mergeHistoryPages(historyPages),
    [historyPages],
  )
  const persistedUserMessages = historyQuery.data?.pages[0]?.pagination?.integration_count
    ?? historyData?.messages.filter((message) => message.role === 'user').length
    ?? 0
  const conversationKey = `${user}\0${liveSessionId}`
  const snapshotRevision = liveRun?.snapshotRevision
  const displayedStream = useRef({ key: conversationKey, revision: snapshotRevision, seen: liveItems })
  const entering = displayedStream.current.key !== conversationKey || displayedStream.current.revision !== snapshotRevision
  const seenOnEntry = entering ? liveItems : displayedStream.current.seen
  useLayoutEffect(() => {
    if (entering) displayedStream.current = { key: conversationKey, revision: snapshotRevision, seen: liveItems }
  }, [conversationKey, snapshotRevision, entering, liveItems])
  const savedOnEntry = useMemo(() => new Set(seenOnEntry), [seenOnEntry])
  const revealItems = useMemo(() => new Set(!stopping
    ? liveItems.filter(item => !savedOnEntry.has(item) && (item.kind === 'reasoning' ? item.streaming
        : item.kind === 'message' && item.role === 'assistant' && item.streaming))
    : []), [liveItems, stopping, savedOnEntry])
  const handoffReady = liveRun?.phase === 'awaiting_history'
    && (!liveRun.recovered || historyQuery.dataUpdatedAt >= (liveRun.historyUpdatedAfter || 0))
    && persistedUserMessages > liveRun.historyUserMessages
  const visibleLiveItems = handoffReady || hasNewer ? EMPTY_CHAT_ITEMS : liveItems
  useOutputMotion(scrollRef, liveItems, seenOnEntry, stopping || hasNewer || handoffReady)
  const liveIntegrationNumbers = useMemo(() => new Set(liveRun?.recovered ? [] : visibleLiveItems.flatMap((item) => (
    (item.kind === 'execution_marker' || item.kind === 'message' && item.role === 'user')
      && item.integrationNumber !== undefined
      ? [item.integrationNumber] : []
  ))), [visibleLiveItems, liveRun?.recovered])
  const historyItems = useMemo(
    () => buildHistoryItems(historyData, liveIntegrationNumbers),
    [historyData, liveIntegrationNumbers],
  )
  const conversationIntegrationCount = Math.max(persistedUserMessages, ...liveIntegrationNumbers)
  const items = useMemo(
    () => mergeHistoryAndLiveItems(historyItems, visibleLiveItems),
    [historyItems, visibleLiveItems],
  )
  const { cancel: cancelResume, gesture, check: checkBottom } = useBottomFollow(
    historyScope, !hasNewer && !navigationTarget && items.length > 0, followLatest, setFollowLatest,
  )
  useLayoutEffect(() => {
    const conversationKey = `${user}\u0000${sessionId}`
    if (conversationKeyRef.current === conversationKey) return
    conversationKeyRef.current = conversationKey
    if (!running) lastAttemptSessionRef.current = sessionId
    followOutputRef.current = followLatest
    lastScrollTopRef.current = 0
    undoneRoundBaselineRef.current = null
    setEditedSources(new Set())
    setCopiedItem('')
    if (!running) setActiveRunId('', user, sessionId)
    setKnowledgeDrawerOpen(false)
    setCapabilityDrawerOpen(false)
    setConversationBusy('')
    // Save temporarily detaches the URL. A rejected close restores the same
    // space: retain its retry feedback, but never carry it to another space/user.
    setConversationFeedback(current => current?.retryScope && (
      current.retryScope === conversationKey
      || (!sessionId && current.retryScope.startsWith(`${user}\u0000`))
    ) ? current : null)
    setPlanOverrides({})
    setPlanMutationNotices({})
    setRunRetryNotice(null)
    setRunErrorNotice(null)
  }, [abortChatRun, user, sessionId, running, followLatest, setActiveRunId])

  useLayoutEffect(() => {
    historyLoadRef.current = null
    finishMessageNavigation()
    return () => {
      historyLoadRef.current = null
      navigationTargetRef.current = null
    }
  }, [finishMessageNavigation, historyScope])

  useLayoutEffect(() => {
    if (!followOutputRef.current || !windowed || (!running && !hasNewer)) return
    historyLoadRef.current = null
    finishMessageNavigation()
    if (hasNewer) resetRange()
  }, [running, windowed, hasNewer, resetRange, finishMessageNavigation])

  const { releasePosition, alignPosition } = useChatReadingPosition(
    sessionId ? JSON.stringify([user, sessionId]) : '', items.length > 0,
    scrollRef, lastScrollTopRef, followOutputRef, anchor => {
      if (!windowed || !userIndex?.some(message => `history_${message.card_id}_user` === anchor.id)) return false
      navigationTargetRef.current = anchor
      setNavigationTarget(anchor)
      return true
    },
  )
  const pauseFollowing = useCallback(() => {
    releasePosition()
    cancelResume()
    stopFollowing()
  }, [cancelResume, stopFollowing, releasePosition])
  const handleScrollIntent = (delta?: number) => {
    releasePosition()
    if (navigationTargetRef.current?.offset !== undefined) {
      historyLoadRef.current = null
      finishMessageNavigation()
    }
    stopFollowing()
    if ((delta ?? 0) < 0) cancelResume()
    else if (!historyLoadRef.current && !navigationTargetRef.current) gesture()
  }

  useEffect(() => {
    if (liveRun?.phase !== 'awaiting_history' || !liveRun.recovered) return
    void queryClient.invalidateQueries({ queryKey: ['history', user, sessionId], exact: true })
  }, [queryClient, user, sessionId, liveRun?.phase, liveRun?.runId, liveRun?.recovered])

  useEffect(() => {
    if (!runErrorNotice || runErrorNotice.id === 'connection') return
    const timer = window.setTimeout(() => setRunErrorNotice(null), 10_000)
    return () => window.clearTimeout(timer)
  }, [runErrorNotice])

  useEffect(() => {
    if (!handoffReady || !liveSessionId) return
    clearChatRun(user, liveSessionId)
  }, [clearChatRun, handoffReady, liveSessionId, user])

  useEffect(() => {
    const prompt = searchParams.get('prompt')
    if (!prompt) return
    setDraft(prompt)
    const next = new URLSearchParams(searchParams)
    next.delete('prompt')
    setSearchParams(next, { replace: true })
  }, [searchParams, setSearchParams, setDraft])

  useLayoutEffect(followReveal, [followReveal, items.length, liveItems, running, hasNewer])

  useLayoutEffect(() => {
    const load = historyLoadRef.current
    const element = scrollRef.current
    if (!load || !element) return
    const { snapshot } = load
    const committed = windowed ? historyPages !== load.pages : historyPageCount > load.pageCount
    if (committed) historyLoadRef.current = null
    if (typeof load.direction === 'object') return
    // Keep the reading anchor stable both when the loading row appears and when
    // earlier cards are inserted. Release the snapshot after the new page commits.
    element.scrollTop = followOutputRef.current ? element.scrollHeight
      : snapshot.anchor?.isConnected
        ? element.scrollTop + snapshot.anchor.getBoundingClientRect().top - snapshot.anchorTop
        : load.direction === 'newer' ? snapshot.scrollTop
        : snapshot.scrollTop + element.scrollHeight - snapshot.scrollHeight
    lastScrollTopRef.current = element.scrollTop
  }, [historyPageCount, historyPages, windowed, isFetchingNextPage])

  const sendTurn = createSendHandler({
    draft, packageReferences, user, running, stopping, uploading, sessionId, draftKey, clientId,
    persistedUserMessages, editingSource, lastAttemptSessionRef, currentUserRef,
    currentLiveSessionRef, undoneRoundBaselineRef,
    locallyCommittedSessionRef, queryClient, beginChatRun, restoreChatRun,
    setRunRetryNoticeFor, setRunErrorNoticeFor, setConversationBusy, setDraft, setPendingUploads,
    setRunning, setActiveRunId,
    setEditedSources, updateChatRunItems, setChatAbortController,
    playCompletionSoundOnce, playFailureSoundOnce,
    refreshSessions, isCurrentConversation, moveDraft, setSessionId,
    refreshOverview, finishChatRun, setStopping, createNewSession, creatingSendSessionRef,
  })
  const send = (...args: Parameters<typeof sendTurn>) => {
    if (!sessionWritable) return Promise.resolve(false)
    setStopNotice(current => current?.key === stopScope ? null : current)
    setForceStop(current => current?.key === durableScope ? null : current)
    return sendTurn(...args)
  }

  const scratchSendRef = useRef<(text: string) => Promise<boolean>>(async () => false)
  const scratchScopeRef = useRef(draftKey)
  scratchScopeRef.current = draftKey
  scratchSendRef.current = async text => {
    if (!sessionWritable || !user || uploading || editingSource || creatingSendSessionRef.current) return false
    if (running || stopping) {
      if (!liveSessionId) return false
      queueNextTurnMessage(user, liveSessionId, {
        id: eventId('follow_up'), content: text, uploadedFiles: [],
        historyUserMessages: Math.max(persistedUserMessages, (liveRun?.historyUserMessages ?? persistedUserMessages) + 1),
        status: 'queued',
      })
      return true
    }
    return send(text, { preserveDraft: true })
  }
  useEffect(() => useScratchSender.getState().bind(draftKey, text =>
    scratchScopeRef.current === draftKey ? scratchSendRef.current(text) : Promise.resolve(false)), [draftKey])

  const sendRef = useRef(send)
  useLayoutEffect(() => { sendRef.current = send })
  useEffect(() => {
    const pending = liveRun?.nextTurnQueue[0]
    if (!sessionWritable || !pending || pending.status !== 'queued' || running || uploading || stopping || providerConfigSaving || editingSource || consumingNextTurnRef.current || !user || !liveSessionId) return
    consumingNextTurnRef.current = true
    setNextTurnMessageStatus(user, liveSessionId, pending.id, 'sending')
    void sendRef.current(pending.content, {
      sessionId: liveSessionId,
      historyUserMessages: Math.max(pending.historyUserMessages, persistedUserMessages, liveRun?.historyUserMessages ?? 0),
      uploadedFiles: pending.uploadedFiles,
      packageReferences: pending.packageReferences,
      internalNextTurn: true,
      preserveDraft: true,
      userMessageId: `next_turn_${pending.id}`,
    }).then((committed) => {
      if (committed) removeNextTurnMessage(user, liveSessionId, pending.id)
      else setNextTurnMessageStatus(user, liveSessionId, pending.id, 'error', '下一轮未成功提交')
    }).catch((error) => {
      setNextTurnMessageStatus(
        user,
        liveSessionId,
        pending.id,
        'error',
        error instanceof Error ? error.message : '下一轮自动发送失败',
      )
    }).finally(() => {
      consumingNextTurnRef.current = false
    })
  }, [liveRun?.nextTurnQueue, liveRun?.historyUserMessages, persistedUserMessages, liveSessionId, removeNextTurnMessage, running, setNextTurnMessageStatus, stopping, uploading, user, editingSource, sessionWritable, providerConfigSaving])

  const uploadFiles = async (files: File[]) => {
    if (!sessionWritable || !user || uploading || conversationBusy || !files.length) return
    const remainingSlots = Math.max(0, 20 - pendingUploads.length)
    if (!remainingSlots) {
      setUploadFeedback({ tone: 'error', text: '每轮最多附加 20 个文件，请先移除部分附件' })
      return
    }
    const accepted = files.slice(0, remainingSlots)
    const skipped = files.length - accepted.length
    const batchDraftKey = draftKey
    const uploadUser = user
    setDraftUploading(batchDraftKey, true)
    setDraftUploadFeedback(batchDraftKey, { tone: 'pending', text: `正在上传 ${accepted.length} 个文件…` })
    try {
      const { uploaded, failures } = await uploadBatch(uploadUser, accepted)
      if (uploaded.length) setDraftUploads(batchDraftKey, (current) => [...current, ...uploaded].slice(0, 20))
      const messages: string[] = []
      if (failures.length) messages.push(`${failures.length} 个文件上传失败：${failures[0].message}`)
      if (skipped) messages.push(`${skipped} 个文件因每轮 20 项限制未上传`)
      setDraftUploadFeedback(batchDraftKey, messages.length ? { tone: 'error', text: messages.join('；') } : null)
      if (uploaded.length) await queryClient.invalidateQueries({ queryKey: ['user-files', uploadUser, 'file_upload'] })
    } finally {
      setDraftUploading(batchDraftKey, false)
    }
  }
  const newConversation = async () => {
    const previousDraftKey = draftKey
    abortChatRun(user, liveSessionId, effectiveRunId, chatRunToken)
    const created = await createNewSession()
    if (!created) throw new Error('新对话未创建，请重试。')
    clearDraft(previousDraftKey)
    if (liveSessionId) clearChatRun(user, liveSessionId)
  }

  const directlyNewConversation = async () => {
    if (!user || running || stopping || conversationBusy || newExecutingRef.current) return
    newExecutingRef.current = true
    setConversationBusy('new')
    setConversationFeedback(null)
    const targetUser = user
    const targetSession = liveSessionId
    try {
      // Create first; switching the URL releases only this page's old lease.
      // Do not close, delete or cancel the old session used by other windows.
      const created = await createNewSession()
      if (!created) throw new Error('新对话未创建，请重试。')
    } catch (error) {
      if (isCurrentConversation(targetUser, targetSession)) {
        setConversationFeedback({
          tone: 'error', text: error instanceof Error ? error.message : t('直接新建对话失败，请重试。'),
        })
      }
    } finally {
      newExecutingRef.current = false
      if (isCurrentConversation(targetUser, targetSession)) setConversationBusy('')
    }
  }

  const saveAndNewConversation = async () => {
    if (running || conversationBusy || saveExecutingRef.current) return
    saveExecutingRef.current = true
    setConversationBusy('save')
    setConversationFeedback(null)
    const previousSessionId = sessionId
    let previousSessionClosed = false
    detachSession()
    try {
      if (previousSessionId) {
        const result = await closeSession(user, previousSessionId, clientId)
        if (result.closed !== true) {
          if (result.deferred && typeof result.retry_after_seconds === 'number'
            && result.retry_after_seconds > 0) {
            throw new Error(t('另有 {count} 个页面或客户端仍在使用此对话，尚未关闭，也未启动后台提取。请关闭其他页面后重试；旧页面停止心跳后，租约预计最多 {seconds} 秒过期。',
              { count: result.active_clients ?? 1, seconds: Math.ceil(result.retry_after_seconds) }))
          }
          throw new Error(result.deferred
            ? t('此对话仍被其他页面或客户端使用，尚未关闭，也未启动后台提取。请关闭其他页面后重试；异常断开的页面可能需要等待在线租约过期。')
            : t('当前对话尚未确认关闭，未创建新对话，请重试。'))
        }
        previousSessionClosed = true
      }
      await newConversation()
    } catch (error) {
      if (previousSessionId && !previousSessionClosed) setSessionId(previousSessionId)
      setConversationFeedback({
        tone: 'error', text: error instanceof Error ? error.message : '保存当前对话失败',
        retryScope: previousSessionId && !previousSessionClosed ? `${user}\u0000${previousSessionId}` : undefined,
      })
    } finally {
      saveExecutingRef.current = false
      setConversationBusy('')
    }
  }

  const clearConversation = async () => {
    if (running || conversationBusy || clearExecutingRef.current) return
    clearRemovedRef.current = false
    setClearError('')
    setClearTarget({ user, sessionId, committed: hasCommitted })
  }

  useEffect(() => {
    if (!clearTarget || clearExecutingRef.current) return
    if (clearTarget.user !== user || (sessionId !== clearTarget.sessionId && !clearRemovedRef.current)) {
      setClearTarget(null)
      setClearError('')
    }
  }, [user, sessionId, clearTarget])

  const confirmClearConversation = async () => {
    if (!clearTarget || running || conversationBusy || clearExecutingRef.current) return
    if (clearTarget.user !== user || (!clearRemovedRef.current && clearTarget.sessionId !== sessionId)) return
    // 同步锁防止连点；目标在打开确认时固定，重试新建失败时不能再次删除归档。
    clearExecutingRef.current = true
    setClearPending(true)
    setClearError('')
    setConversationBusy('clear')
    setConversationFeedback(null)
    const previousSessionId = clearTarget.sessionId
    detachSession()
    try {
      if (previousSessionId && clearTarget.committed && !clearRemovedRef.current) {
        await deleteSession(user, previousSessionId, clientId)
        clearRemovedRef.current = true
        notifySessionDeleted(previousSessionId)
        queryClient.removeQueries({ queryKey: ['history', user, previousSessionId] })
        if (locallyCommittedSessionRef.current === previousSessionId) locallyCommittedSessionRef.current = ''
        void refreshSessions()
        refreshOverview()
      } else if (previousSessionId && !clearRemovedRef.current) {
        await closeSession(user, previousSessionId, clientId)
        clearRemovedRef.current = true
      }
      const created = await createNewSession()
      if (!created) throw new Error('新对话未创建，请重试。')
      clearDraft(chatDraftKey(clearTarget.user, previousSessionId))
      if (previousSessionId) clearChatRun(clearTarget.user, previousSessionId)
      setClearTarget(null)
    } catch (error) {
      if (previousSessionId && !clearRemovedRef.current) setSessionId(previousSessionId)
      const message = error instanceof Error ? error.message : '清空当前对话失败'
      setClearError(clearRemovedRef.current
        ? `原对话已清理，但新对话创建失败：${message}。重试只创建新对话，不会重复删除。`
        : message)
    } finally {
      clearExecutingRef.current = false
      setClearPending(false)
      setConversationBusy('')
    }
  }

  const compressCurrentConversation = async () => {
    if (running || conversationBusy) return
    if (!sessionId || !hasCommitted) {
      setConversationFeedback({ tone: 'error', text: '当前对话尚未归档，暂时无法压缩。' })
      return
    }
    setConversationBusy('compress')
    setConversationFeedback(null)
    useCompressionStatus.getState().setStatus(user, sessionId, {
      status: 'started', trigger: 'manual', historyTokensBefore: 0,
      historyTokensAfter: 0, absorbedCards: 0, content: '',
    })
    try {
      const result = await compressSession(user, sessionId)
      const compressionText = result.compressed
        ? `上下文压缩完成，已整理 ${result.absorbed_cards} 张历史卡片。`
        : '当前上下文暂时无需压缩。'
      const memory = result.memory
      const memoryText = memory.status === 'queued'
        ? (Number(memory.pending_cards || 0) > 0
            ? `记忆提取已转入后台，共有 ${Number(memory.pending_cards)} 张卡片待处理。`
            : '记忆提取已转入后台。')
        : memory.status === 'completed'
          ? (memory.candidates > 0
            ? `已同步提取 ${memory.candidates} 条记忆候选。`
            : '记忆提取已完成，本次没有需要保存的新记忆。')
        : memory.status === 'skipped'
          ? (memory.reason === 'already_processed'
              ? '记忆已是最新状态。'
              : memory.reason === 'memory_extraction_disabled'
                ? '记忆提取已按配置关闭。'
                : '当前没有可提取的历史卡片。')
          : memory.error?.message
            ? `记忆提取任务登记失败：${memory.error.message}`
            : '记忆提取未完成，已保留待后台重试。'
      setConversationFeedback({
        tone: memory.status === 'failed' ? 'error' : 'success',
        text: `${compressionText}${memoryText}`,
      })
      useCompressionStatus.getState().setStatus(user, sessionId, {
        status: 'ready', trigger: 'manual',
        historyTokensBefore: Number(result.context?.history_tokens_before || 0),
        historyTokensAfter: Number(result.context?.history_tokens_after || 0),
        absorbedCards: Number(result.absorbed_cards || 0), content: compressionText,
      })
      if (result.compressed) refreshSessionSummary(queryClient, user, sessionId)
      refreshOverview()
    } catch (error) {
      const message = error instanceof Error ? error.message : '手动上下文压缩失败'
      useCompressionStatus.getState().setStatus(user, sessionId, {
        status: 'failed', trigger: 'manual',
        historyTokensBefore: 0, historyTokensAfter: 0, absorbedCards: 0, content: message,
      })
      setConversationFeedback({ tone: 'error', text: message })
    } finally {
      setConversationBusy('')
    }
  }

  const editAndResend = () => {
    if (!sessionWritable || running || uploading || conversationBusy || editingSource || lastUserMessage?.kind !== 'message') return
    const targetSession = sessionId || lastAttemptSessionRef.current
    if (!targetSession || conversationIntegrationCount < 1 || !lastUserMessage.integrationId) return
    setConversationFeedback(null)
    const { id, content, attachments, packageReferences: references = [] } = lastUserMessage
    useChatDraftStore.getState().replaceDraft(draftKey, {
      ...EMPTY_CHAT_DRAFT,
      text: withPackageReferenceLines(content, references),
      packageReferences: references,
      pendingUploads: attachments?.map(uploadFromAttachment) ?? [],
      editingSource: {
        id, content, integrationId: lastUserMessage.integrationId, sessionId: targetSession, remainingRounds: conversationIntegrationCount,
        previousDraft: draftSnapshot,
      },
    })
    window.requestAnimationFrame(() => {
      const input = document.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息内容"]')
      if (!input) return
      input.focus()
      input.setSelectionRange(input.value.length, input.value.length)
    })
  }

  const cancelEditAndResend = () => {
    if (!editingSource || uploading || conversationBusy) return
    useChatDraftStore.getState().replaceDraft(draftKey, editingSource.previousDraft)
    setRunErrorNotice(null)
    setConversationFeedback(null)
  }

  const copyMessage = async (id: string, content: string) => {
    await copyText(content)
    setCopiedItem(id)
    window.clearTimeout(copyTimer.current)
    copyTimer.current = window.setTimeout(() => setCopiedItem((current) => current === id ? '' : current), copyFeedbackDuration())
  }

  const queueFollowUp = () => {
    if (!sessionWritable || editingSource) return
    const content = draft.trim()
    const uploadedFiles = pendingUploads.map((file) => ({ ...file }))
    if ((!content && !uploadedFiles.length) || !user || uploading) return
    if (!running && !stopping) {
      void send(undefined, { uploadedFiles })
      return
    }
    if (!liveSessionId) return
    queueNextTurnMessage(user, liveSessionId, {
      id: eventId('follow_up'), content, uploadedFiles, packageReferences,
      historyUserMessages: Math.max(persistedUserMessages, (liveRun?.historyUserMessages ?? persistedUserMessages) + 1),
      status: 'queued',
    })
    setDraft('')
    if (uploadedFiles.length) setDraftUploads(draftKey, (current) => removeSubmittedUploads(current, uploadedFiles))
  }

  const sendGuidance = async (message: PendingNextTurnMessage) => {
    if (message.packageReferences?.length) return
    if (!sessionWritable || !user || !running || stopping || !effectiveRunId || !liveSessionId || !['queued', 'error'].includes(message.status)) return
    const targetUser = user
    const targetSession = liveSessionId
    const targetRunId = effectiveRunId
    const id = message.id
    const claimKey = `${targetUser}\u0000${targetSession}\u0000${id}`
    if (guidingFollowUpsRef.current.has(claimKey)) return
    guidingFollowUpsRef.current.add(claimKey)
    const guidance = message.content
    const mode = message.mode ?? 'interrupt'
    const uploadedFiles = message.uploadedFiles ?? []
    const attachments = uploadedFiles.map(pendingInputAttachment)
    const displayText = guidance || `附件引导：${uploadedFiles.map((file) => file.name).join('、')}`
    const removePendingGuidance = () => updateChatRunItems(targetUser, targetSession, (current) => current.filter((item) => item.id !== id))
    setNextTurnMessageStatus(targetUser, targetSession, id, 'guiding')
    updateChatRunItems(targetUser, targetSession, (current) => [...current, {
      id,
      kind: 'guidance',
      guidanceId: id,
      mode,
      content: displayText,
      attachments,
      status: mode === 'background' ? 'submitting' : 'queued',
    }])
    try {
      const result = await submitGuidance(targetUser, targetRunId, guidance, {
        sessionId: targetSession,
        guidanceId: id,
        uploadedFiles: uploadedFiles.map((file) => file.path),
        mode,
      })
      if (result.status === 'queued_next_turn') {
        removePendingGuidance()
        setNextTurnMessageStatus(targetUser, targetSession, id, 'queued')
      } else {
        if (mode === 'background') {
          updateChatRunItems(targetUser, targetSession, (current) => current.map((item) => (
            item.kind === 'guidance' && item.id === id && item.status === 'submitting'
              ? { ...item, status: 'queued' }
              : item
          )))
        }
        removeNextTurnMessage(targetUser, targetSession, id)
      }
    } catch (error) {
      removePendingGuidance()
      if (mode === 'interrupt' && error instanceof ApiError && error.status === 404) {
        setNextTurnMessageStatus(targetUser, targetSession, id, 'queued')
      } else {
        setNextTurnMessageStatus(targetUser, targetSession, id, 'error', error instanceof Error ? error.message : '本轮引导提交失败')
      }
    } finally {
      guidingFollowUpsRef.current.delete(claimKey)
    }
  }

  const guideDraft = (mode: GuidanceMode) => {
    if (!sessionWritable || editingSource) return
    if (packageReferences.length) {
      setConversationFeedback({ tone: 'error', text: t('含能力包引用的消息只能发到下一轮。') })
      return
    }
    const content = draft.trim()
    const uploadedFiles = pendingUploads.map((file) => ({ ...file }))
    if (
      (!content && !uploadedFiles.length)
      || !user
      || uploading
      || !running
      || stopping
      || !effectiveRunId
      || !liveSessionId
    ) return
    const message: PendingNextTurnMessage = {
      id: eventId('guidance'),
      content,
      mode,
      uploadedFiles,
      historyUserMessages: Math.max(
        persistedUserMessages,
        (liveRun?.historyUserMessages ?? persistedUserMessages) + 1,
      ),
      status: 'queued',
    }
    queueNextTurnMessage(user, liveSessionId, message)
    setDraft('')
    if (uploadedFiles.length) {
      setDraftUploads(draftKey, (current) => removeSubmittedUploads(current, uploadedFiles))
    }
    void sendGuidance(message)
  }

  const activePlan = sessionId
    && hasCommitted
    && overview?.session_id === sessionId
    ? overview.active_plan
    : null
  const lastUserMessage = hasNewer ? undefined : [...items].reverse().find((item) => item.kind === 'message' && item.role === 'user')
  const latestRunningGuidance = running
    ? [...visibleLiveItems].reverse().find((item): item is GuidanceItem => item.kind === 'guidance' && !item.finalized)
    : undefined
  const followUpQueue = liveRun?.nextTurnQueue ?? []
  const guidancePreviewItem: GuidanceDisplayItem | undefined = latestRunningGuidance
    && !followUpQueue.some((message) => message.id === latestRunningGuidance.id && message.status !== 'guiding')
    ? latestRunningGuidance : undefined
  const regenerateLastResponse = async () => {
    if (!sessionWritable || running || uploading || conversationBusy || editingSource || lastUserMessage?.kind !== 'message') return
    const targetSession = sessionId || lastAttemptSessionRef.current
    if (!targetSession || conversationIntegrationCount < 1 || !lastUserMessage.integrationId) return
    const { content, attachments, packageReferences: references = [] } = lastUserMessage
    setConversationFeedback(null)
    await send(withPackageReferenceLines(content, references), {
      sessionId: targetSession,
      regenerate: { content, integrationId: lastUserMessage.integrationId, remainingRounds: conversationIntegrationCount },
      uploadedFiles: attachments?.map(uploadFromAttachment) ?? [],
      packageReferences: references,
      preserveDraft: true,
    })
  }
  const commandRef = useRef<(action: ConversationCommandAction) => void>(() => {})
  useLayoutEffect(() => {
    commandRef.current = action => {
      if (action === 'new') void directlyNewConversation()
      else if (!sessionWritable) return
      else if (action === 'save') void saveAndNewConversation()
      else if (action === 'clear') void clearConversation()
      else if (action === 'compress') void compressCurrentConversation()
      else if (action === 'retry') void regenerateLastResponse()
    }
  })
  useEffect(() => {
    const handleConversationCommand = (event: Event) =>
      commandRef.current((event as CustomEvent<ConversationCommandAction>).detail)
    window.addEventListener(CONVERSATION_COMMAND_EVENT, handleConversationCommand)
    return () => window.removeEventListener(CONVERSATION_COMMAND_EVENT, handleConversationCommand)
  }, [])
  const recentTasks = useMemo(() => buildScheduledTaskItems(tasksQuery.data?.cron_tasks || []), [tasksQuery.data])
  const { commandPlanStatus, planActions: writablePlanActions } = createPlanWorkflow({
    user, running, sessionId, clientId, persistedUserMessages, planMutationNotices,
    lastAttemptSessionRef, currentUserRef, currentLiveSessionRef,
    locallyCommittedSessionRef, queryClient, setLiveItems, setPlanOverrides,
    setPlanMutationNotices, beginChatRun, restoreChatRun, setRunRetryNoticeFor, setRunErrorNoticeFor,
    updateChatRunItems, setRunning, setActiveRunId,
    setChatAbortController, playCompletionSoundOnce, playFailureSoundOnce,
    refreshSessions, isCurrentConversation, setSessionId, refreshOverview,
    finishChatRun, setStopping, setCollapsedPlans, navigate,
  })
  const planStartNotice = running || stopping || executionPending ? '上一轮还在收尾，结束后可以继续执行。'
    : runStatusChecking ? '正在核对会话状态…' : undefined
  const planActions = (plan: PlanSummary) => {
    const actions = writablePlanActions(plan)
    return { ...(sessionWritable ? actions : { onToggleCollapse: actions.onToggleCollapse }), startBlockedNotice: planStartNotice }
  }
  const persistedPlans = useMemo(() => tasksQuery.data?.plans ?? [], [tasksQuery.data?.plans])
  const persistedPlanById = useMemo(
    () => new Map(persistedPlans.map((plan) => [plan.plan_id, plan])),
    [persistedPlans],
  )
  const resolvePlan = useCallback((plan: PlanSummary) => {
    const candidates = [plan, persistedPlanById.get(plan.plan_id), planOverrides[plan.plan_id]].filter((value): value is PlanSummary => Boolean(value))
    return candidates.reduce((latest, candidate) => candidate.revision > latest.revision ? candidate : latest)
  }, [persistedPlanById, planOverrides])
  const renderedPlanIds = useMemo(
    () => new Set(items.filter((item): item is Extract<ChatItem, { kind: 'task_plan' }> => item.kind === 'task_plan').map((item) => item.plan.plan_id)),
    [items],
  )
  const persistedSessionPlans = useMemo(
    () => persistedPlans.filter((plan) => plan.session_id === sessionId && !renderedPlanIds.has(plan.plan_id)).map(resolvePlan),
    [persistedPlans, renderedPlanIds, resolvePlan, sessionId],
  )
  const renderedSessionPlans = useMemo(
    () => items
      .filter((item): item is Extract<ChatItem, { kind: 'task_plan' }> => item.kind === 'task_plan')
      .map((item) => resolvePlan(item.plan)),
    [items, resolvePlan],
  )
  const requestedPlan = persistedPlans.find(plan => plan.plan_id === searchParams.get('plan_id')
    && plan.session_id === sessionId && (plan.source || 'web') === 'web'
    && ['pending', 'approved', 'paused', 'failed'].includes(plan.status))
  const dockedPlan = requestedPlan ? resolvePlan(requestedPlan) : selectDockedPlan(renderedSessionPlans) ?? selectDockedPlan(persistedSessionPlans)
  const stopCurrentRun = async () => {
    if (dockedPlan?.status === 'running') {
      void commandPlanStatus(dockedPlan, 'pause')
    }
    const targetUser = user
    const targetSession = liveSessionId
    const targetRunId = effectiveRunId
    if (!targetUser || !targetSession || !targetRunId || stopping) return
    const scopeKey = `${targetUser}\u0000${targetSession}`
    setStopping(true, targetUser, targetSession, targetRunId, chatRunToken)
    setStopNotice({ key: scopeKey, phase: 'requesting', text: '停止请求中…' })
    const accepted = await executeStopRequest(
      () => cancelRun(targetUser, targetRunId, targetSession),
      (error) => {
        const message = error instanceof Error
          ? `紧急停止请求失败：${error.message}`
          : '紧急停止请求失败，运行可能仍在继续，请重试停止。'
        setStopNotice(current => current?.key === scopeKey && current.phase !== 'stopped'
          ? { key: scopeKey, phase: 'unknown', text: `停止状态未知：${message}` } : current)
        if (!isCurrentConversation(targetUser, targetSession)) return
        setRunErrorNotice({ id: eventId('stop-error'), message })
      },
      (result) => {
        const phase = result.status === 'stopping' ? 'requested' : 'stopped'
        setStopNotice(current => {
          if (current?.key !== scopeKey || current.phase === 'stopped') return current
          return {
            key: scopeKey, phase,
            text: phase === 'requested' ? '已请求停止，等待后台确认…' : '已停止（后台已确认）',
          }
        })
      },
    )
    if (!accepted) setStopping(false, targetUser, targetSession, targetRunId, chatRunToken)
  }
  const stopPersistedExecution = async () => {
    if (!user || !sessionId || !canForceStop || forceStopPendingRef.current === durableScope) return
    const targetUser = user
    const targetSession = sessionId
    const key = durableScope
    forceStopPendingRef.current = key
    setForceStop({ key, phase: 'requesting', text: '正在请求停止后台执行…' })
    try {
      const result = await stopSessionExecution(targetUser, targetSession)
      setForceStop(current => current?.key !== key ? current : {
        key,
        phase: result.confirmed ? 'stopped' : result.requested ? 'requested' : 'unknown',
        text: result.confirmed
          ? '后台执行已停止，可继续发送消息。'
          : result.requested
            ? '已请求停止，等待后台确认…'
            : '后台执行停止尚未确认，请核对遗留依赖。',
      })
    } catch (error) {
      setForceStop(current => current?.key !== key ? current : {
        key,
        phase: 'unknown',
        text: `后台执行停止状态未知：${error instanceof Error ? error.message : '请求失败'}`,
      })
    } finally {
      forceStopPendingRef.current = ''
      refreshChatRun()
    }
  }
  const revealPlan = (plan: PlanSummary) => {
    if (plan.plan_id !== dockedPlan?.plan_id) {
      navigate(`/tasks?user=${encodeURIComponent(user)}`)
      return
    }
    setCollapsedPlans((current) => {
      const next = new Set(current)
      next.delete(plan.plan_id)
      return next
    })
    window.requestAnimationFrame(() => {
      const dock = taskPlanDockRef.current
      const card = dock?.querySelector('[data-task-plan]')
      if (!dock?.clientHeight || !card) return
      dock.scrollBy({ top: card.getBoundingClientRect().top - dock.getBoundingClientRect().top, behavior: 'smooth' })
    })
  }
  const totalRounds = Math.max(
    persistedUserMessages,
    Number(overview?.context.integration_count || 0),
  )
  const loadHistory = useCallback(async (direction: HistoryDirection) => {
    const element = scrollRef.current
    if (!element || isFetching || historyLoadRef.current) return
    if ((direction === 'older' && !hasNextPage) || (direction === 'newer' && !hasNewer)) return
    const load = { pageCount: historyPageCount, snapshot: captureHistoryScroll(element), pages: historyPages, direction }
    historyLoadRef.current = load
    const navigation = navigationTargetRef.current
    pauseFollowing()
    let failure: string
    try {
      if (windowed) {
        if (await readRange(direction, () => historyLoadRef.current === load)) return
        failure = USER_MESSAGE_NOT_FOUND
      } else {
        const result = await fetchNextPage({ cancelRefetch: false, throwOnError: true })
        if ((result.data?.pages.length ?? 0) > load.pageCount) return
        failure = '未能载入更早的对话。请重新选择轮次重试。'
      }
    } catch (error) {
      failure = `${error instanceof Error ? error.message : '历史读取失败'}。请重新选择轮次重试。`
    }
    if (historyLoadRef.current !== load) return
    historyLoadRef.current = null
    if (navigation && navigationTargetRef.current === navigation) finishMessageNavigation(failure)
    else if (!navigation) setConversationFeedback({ tone: 'error', text: failure })
  }, [pauseFollowing, fetchNextPage, finishMessageNavigation, hasNextPage, hasNewer, historyPageCount, historyPages, isFetching, readRange, windowed])

  const handleHistoryWheel = (event: React.WheelEvent<HTMLDivElement>) => {
    if (!event.currentTarget.contains(event.target as Node) || event.ctrlKey || event.defaultPrevented || navigationTargetRef.current || historyLoadRef.current) return
    const el = event.currentTarget
    // At the boundary (including a short first page) the browser emits no scroll event.
    const older = event.deltaY < 0 && el.scrollTop <= 1
    const newer = event.deltaY > 0 && isNearScrollBottom(el, 1)
    if (!older && !newer) return
    if (innerScrollConsumesWheel(event.target, el, event.deltaY)) return cancelResume()
    if (older) void loadHistory('older')
    else {
      if (hasNewer) void loadHistory('newer')
      else checkBottom(el)
    }
  }

  const handleChatScroll = () => {
    const element = scrollRef.current
    if (!element) return
    const movingUp = element.scrollTop < lastScrollTopRef.current
    const movingDown = element.scrollTop > lastScrollTopRef.current
    if (movingUp || movingDown) releasePosition()
    lastScrollTopRef.current = element.scrollTop
    if (navigationTargetRef.current) return
    if (historyLoadRef.current) {
      // The reader may keep scrolling while the next page is in flight.
      historyLoadRef.current.snapshot = captureHistoryScroll(element)
      return
    }
    if (movingUp) cancelResume()
    else if (!followOutputRef.current) checkBottom(element)
    if (movingDown && hasNewer && isNearScrollBottom(element, Math.max(480, element.clientHeight))) {
      void loadHistory('newer')
      return
    }
    if (movingUp && hasNextPage) {
      const first = historyData?.pagination?.first_integration_number ?? 0
      // Inspect only the boundary row, not the layout of every user bubble on each scroll event.
      const edge = Array.from(element.querySelectorAll<HTMLElement>('[data-integration-number]'))
        .find(row => !shouldPrefetchEarlierHistory(Number(row.dataset.integrationNumber), first, hasNextPage))
      const close = edge && edge.getBoundingClientRect().top >= element.getBoundingClientRect().top + element.clientHeight / 2
      if (element.scrollTop <= Math.max(480, element.clientHeight * 1.5) || close) {
        void loadHistory('older')
        return
      }
    }
    if (movingUp && !isNearScrollBottom(element)) pauseFollowing()
  }
  const handleChatContentClick = (event: MouseEvent<HTMLDivElement>) => {
    const target = event.target as Element
    if (!target.closest('.assistant-process-toggle, .tool-call-head, .trace-head')) return
    pauseFollowing()
  }
  const jumpToUserMessage = ({ id }: UserMessageMarker) => {
    if (navigationTargetRef.current?.id === id) return
    pauseFollowing()
    setConversationFeedback(null)
    if (windowed) historyLoadRef.current = null
    const target = { id }
    navigationTargetRef.current = target
    setNavigationTarget(target)
  }
  useEffect(() => {
    if (!navigationTarget || navigationTargetRef.current !== navigationTarget) return
    const element = scrollRef.current
    if (!element) return
    const target = Array.from(element.querySelectorAll<HTMLElement>('[data-user-message-id]'))
      .find((candidate) => candidate.dataset.userMessageId === navigationTarget.id)
    const indexed = windowed && userIndex?.find(message => `history_${message.card_id}_user` === navigationTarget.id)
    const bounds = historyData?.pagination
    const turns = bounds?.cursor_unit === 'integration'
    const seq = indexed ? (turns ? indexed.integration_number : indexed.seq) : undefined
    const outside = bounds && seq !== undefined && (seq < (turns ? bounds.first_integration_number : bounds.first_seq)
      || seq > (turns ? bounds.last_integration_number : bounds.last_seq))
    if (!target || outside) {
      if (isFetching || historyLoadRef.current) return
      if (seq !== undefined) {
        if (bounds && !outside) finishMessageNavigation(USER_MESSAGE_NOT_FOUND)
        else void loadHistory({ seq, id: navigationTarget.id })
      } else if (windowed && hasNewer) resetRange()
      else if (!windowed && hasNextPage) void loadHistory('older')
      else finishMessageNavigation(USER_MESSAGE_NOT_FOUND)
      return
    }
    if (navigationTarget.offset !== undefined) {
      alignPosition(element, target, navigationTarget.offset)
      finishMessageNavigation()
      return
    }
    const containerRect = element.getBoundingClientRect()
    const targetRect = target.getBoundingClientRect()
    const top = targetRect.top - containerRect.top + element.scrollTop
      - Math.max(24, (element.clientHeight - targetRect.height) / 2)
    if (typeof element.scrollTo === 'function') element.scrollTo({ top: Math.max(0, top), behavior: 'instant' })
    else element.scrollTop = Math.max(0, top)
    // The jump itself must not be mistaken for a reader scrolling up to load history.
    lastScrollTopRef.current = element.scrollTop
    if (historyLoadRef.current) historyLoadRef.current.snapshot = captureHistoryScroll(element)
    finishMessageNavigation()
  }, [alignPosition, finishMessageNavigation, hasNextPage, isFetching, items, loadHistory, navigationTarget, userIndex, windowed, hasNewer, historyData, resetRange])
  const resumeFollowingOutput = () => setFollowLatest?.(true)
  useLayoutEffect(() => {
    if (followLatest === followOutputRef.current) return
    releasePosition()
    followOutputRef.current = followLatest
    const element = scrollRef.current
    if (!element || !followLatest) return
    finishMessageNavigation()
    if (windowed) {
      historyLoadRef.current = null
      if (hasNewer) {
        resetRange()
        return
      }
    }
    if (typeof element.scrollTo === 'function') element.scrollTo({
      top: element.scrollHeight,
      behavior: window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth',
    })
    else element.scrollTop = element.scrollHeight
  }, [followLatest, finishMessageNavigation, windowed, hasNewer, resetRange, releasePosition])
  const referenceKnowledge = (document: KnowledgeDocumentSummary) => {
    const referenceId = `${document.scope}:${document.relative_path}`
    const root = knowledgeQuery.data!.roots.find((entry) => entry.scope === document.scope)!
    const reference = knowledgeReferencePrompt(document, root.relative_path)
    setDraft((current) => {
      if (current.includes(reference) || current.includes(`[知识库引用 ${referenceId}]`)) return current
      const existing = current.trimEnd()
      return existing ? `${existing}\n${reference}` : reference
    })
    setKnowledgeDrawerOpen(false)
  }
  const referenceKnowledgeDirectory = (scope: 'user' | 'shared' | 'global', relativePath: string, name: string) => {
    const referenceId = `${scope}:${relativePath}`
    const marker = `[知识库目录引用 ${referenceId}]`
    const root = knowledgeQuery.data!.roots.find((entry) => entry.scope === scope)!
    const reference = knowledgeReferencePrompt(
      { scope, relative_path: relativePath, title: name }, root.relative_path, true,
    )
    setDraft((current) => {
      if (current.includes(reference) || current.includes(marker)) return current
      const existing = current.trimEnd()
      return existing ? `${existing}\n${reference}` : reference
    })
    setKnowledgeDrawerOpen(false)
  }
  const referenceCapability = (item: CapabilityReferenceItem) => {
    const marker = capabilityReferenceMarker(item)
    const reference = capabilityReferencePrompt(item)
    setDraft((current) => {
      if (current.includes(reference) || current.includes(marker)) return current
      const existing = current.trimEnd()
      return existing ? `${existing}\n${reference}` : reference
    })
    setCapabilityDrawerOpen(false)
  }
  const referencePackage = (item: PackageReference, candidate: ReferenceCandidate) => {
    const store = useChatDraftStore.getState()
    const current = store.drafts[draftKey] ?? EMPTY_CHAT_DRAFT
    const entry = packageReferenceDraft(item, candidate, randomUUID())
    const previous = current.packageReferences.find(value => value.key === entry.key)
    if (current.packageReferences.length >= 8 && !previous) {
      setConversationFeedback({ tone: 'error', text: t('每条消息最多引用 8 个能力包。') })
      return
    }
    const marker = packageReferenceMarker(entry.key)
    const text = current.text.split('\n').filter(line => !line.trimStart().startsWith(marker)).join('\n').trimEnd()
    store.setMessage(draftKey, [text, entry.line].filter(Boolean).join('\n'),
      [...current.packageReferences.filter(value => value.key !== entry.key), entry])
    setConversationFeedback(null)
    setCapabilityDrawerOpen(false)
  }
  const initializePackage = async (bindingId: string) => {
    setCapabilityDrawerOpen(false)
    try { setPackagePreview({ user, preview: await previewMaterialization(user, bindingId) }) }
    catch (error) {
      setConversationFeedback({ tone: 'error', text: error instanceof Error ? error.message : t('无法预览初始化。') })
    }
  }
  const restoreFollowUp = (message: PendingNextTurnMessage) => {
    if (draft.trim() || pendingUploads.length) {
      setConversationFeedback({ tone: 'error', text: t('请先发送或清空当前草稿。') })
      return
    }
    useChatDraftStore.getState().setMessage(draftKey, message.content, message.packageReferences ?? [])
    setPendingUploads(message.uploadedFiles ?? [])
    removeNextTurnMessage(user, liveSessionId, message.id)
    setCapabilityDrawerOpen(true)
  }
  const conversationItems = useMemo(() => archiveTerminalPlansInConversation(
    items.filter((item) => item.kind !== 'context_compression' && item.kind !== 'subagent_progress'),
    [
      ...persistedPlans
        .filter((plan) => plan.session_id === sessionId)
        .map(resolvePlan),
      ...renderedSessionPlans,
    ],
  ), [items, persistedPlans, renderedSessionPlans, resolvePlan, sessionId])
  const conversationBlocks = useMemo(() => groupConversationItems(conversationItems), [conversationItems])
  const userMessageMarkers = useMemo(
    () => buildUserMessageMarkers(
      hasNewer && !handoffReady ? [...conversationItems, ...liveItems] : conversationItems,
      historyData?.pagination?.first_integration_number ?? 1, userIndex,
    ),
    [conversationItems, historyData?.pagination?.first_integration_number, userIndex, hasNewer, handoffReady, liveItems],
  )
  const showWelcome = sessionWritable && items.length === 0 && !editingSource

  return <><ChatPageView {...{
    firstVisit, isMember, showWelcome, scrollRef, handleChatScroll, handleHistoryWheel, handleChatContentClick, sessionId, historyQuery, sessionWritable, persistedRunStatus, effectiveRunId,
    user, overview, reasoningControl, activePlan, dockedPlan, activeTaskOpen, setActiveTaskOpen, navigate, setDraft,
    recentTasks,
    welcomeTokens: runtimeTokensQuery.data?.tokens,
    liveItems: visibleLiveItems, items, historyData, conversationBlocks, userAvatarUrl, revealItems, followReveal,
    editedSources, running, lastUserMessage, editAndResend, conversationBusy, conversationFeedback, setConversationFeedback, copyMessage, copiedItem,
    resolvePlan, revealPlan, showFollowOutput: !followLatest, handleScrollIntent, resumeFollowingOutput, userMessageMarkers, totalRounds,
    navigatingMessage: Boolean(navigationTarget), jumpToUserMessage, runRetryNotice, setRunErrorNotice, runErrorNotice,
    connectionNotice: liveRun?.connectionNotice,
    persistedExecution,
    durableShellReason,
    forceStopNotice,
    forceStopRequesting: forceStop?.key === durableScope && forceStop.phase === 'requesting',
    canForceStop,
    stopPersistedExecution,
    stopNotice: stopNotice?.key === stopScope ? stopNotice : null,
    taskPlanDockRef, collapsedPlans, todoBoard, todoError,
    planActions, guidancePreviewItem, followUpQueue, queueFollowUp, guideDraft, reorderNextTurnMessages, liveSessionId, removeNextTurnMessage,
    setNextTurnMessageStatus, draft, stopping, pendingUploads, uploading,
    uploadFeedback, setUploadFeedback, setPendingUploads, editingSource, cancelEditAndResend,
    regenerateLastResponse,
    uploadFiles, setCapabilityDrawerOpen,
    setKnowledgeDrawerOpen, sendGuidance, send, stopCurrentRun, knowledgeDrawerOpen,
    knowledgeQuery, referenceKnowledge, referenceKnowledgeDirectory, capabilityDrawerOpen, capabilityItems, expandsQuery, skillsQuery,
    packagesQuery, referencePackage, initializePackage, restoreFollowUp, referenceCapability,
  }} />
    {packagePreview?.user === user && <InstallDialog key={packagePreview.preview.preview_id}
      user={user} preview={packagePreview.preview} onClose={() => setPackagePreview(null)}
      onQueued={() => {
        setPackagePreview(null)
        setConversationFeedback({ tone: 'success', text: t('已加入安装队列，可查看实时进度。') })
        void queryClient.invalidateQueries({ queryKey: marketKey(user) })
      }} />}
    <GlobalConfirmDialog open={Boolean(clearTarget)} title="清空此对话？"
      description={clearRemovedRef.current
        ? '原对话已清理，继续操作只会创建新对话。'
        : '将删除当前对话归档并创建一个新对话，此操作无法撤销。仅清除当前会话，不删除已上传文件。'}
      detail={clearTarget?.sessionId || '当前空白对话'} error={clearError || undefined}
      icon={<Trash2 size={22} />} tone="danger"
      confirmLabel={clearRemovedRef.current ? '重试创建新对话' : '确认清空'}
      pendingLabel="正在清空…" pending={clearPending}
      onConfirm={() => { void confirmClearConversation() }}
      onCancel={() => { if (!clearExecutingRef.current) { setClearTarget(null); setClearError('') } }} />
  </>

}
