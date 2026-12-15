import { t as tr, useLanguage } from '../i18n'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { normalizeLanguage } from '../i18n/locales'
import { AppBackground } from './AppBackground'
import { WorkspaceLauncher, WorkspaceLayout } from './workspace/WorkspaceLayout'
import { useIsMutating, useMutation, useQuery, useQueryClient, type InfiniteData } from '@tanstack/react-query'
import {
  ArrowLeft,
  BookOpen,
  Bot,
  BrainCircuit,
  ChevronDown,
  ChevronLeft,
  CircleGauge,
  History,
  RadioTower,
  ListChecks,
  Menu,
  MessageSquarePlus,
  Moon,
  Settings,
  Shapes,
  Slash,
  Sun,
  Wrench,
  X,
} from 'lucide-react'
import { NavLink, Outlet, useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import {
  closeSession,
  createSession,
  deleteAllSessions,
  deleteSession,
  getHealth,
  getKemoModelCapabilities,
  getOverview,
  getPreferences,
  getSessions,
  getUserAvatarUrl,
  getUsers,
  getVersion,
  logoutAuth,
  patchPreferences,
  patchSessionMarks,
  renameSession,
  retrySessionSummary,
  reopenSession,
  AVATAR_UPDATED_EVENT,
} from '../api/client'
import { KemoIcon, ReferenceIcon } from './KemoIcon'
import { useIconReplay } from '../hooks/useIconReplay'
import { HistorySearchDrawer } from './HistorySearchDrawer'
import { RecentSessionList } from './RecentSessionList'
import { useHistoryBrowser } from './useHistoryBrowser'
import { ConversationFilesPopover } from './ConversationFilesPopover'
import { ApiError } from '../api/transport'
import { ReasoningEffortSelect } from './ReasoningEffortSelect'
import { UserProfileCard } from './UserProfileCard'
import { KemoLogo } from './KemoLogo'
import lifecycleStyles from './SessionLifecycle.module.css'
import modelStyles from './ModelRuntimePopover.module.css'
import type { AuthStatusResponse, ChatItem, HistoryResponse, OverviewResponse, SessionSummary } from '../types/api'
import { useUiStore } from '../store/ui'
import { chatDraftKey, useChatDraftStore, type PendingUploadedFile } from '../store/chatDrafts'
import { createSessionChannel, getPageClientId } from '../sessionClient'
import { forgetSession, rememberSession, restoreWebSession } from '../sessionNavigation'
import { cacheCreatedSession, hasCreatedSessionLease } from '../sessionCreation'
import { watchWebSession, type SessionAccess } from '../webSessionPresence'
import { chatHistoryKey } from '../pages/chatHistory'
import { providerSaveFilter, saveUserConfig } from '../providerConfigSave'
import {
  normalizeKemoReasoningEffort,
  normalizeReasoningEffort,
  reasoningEffortLabel,
  reasoningEffortOptions,
  reasoningEffortOptionsFor,
  selectReasoningEffort,
  type ReasoningEffort,
} from '../reasoningEffort'

import type { ShellOutletContext } from './appShellTypes'
import { useChatRunRegistry } from './useChatRunRegistry'
import { CompressionStatusIndicator } from './CompressionStatusIndicator'
import { useCompressionStatus } from '../store/compressionStatus'
import { useKnowledgeClipboard } from '../store/knowledgeClipboard'
import {
  CONVERSATION_COMMAND_EVENT,
  chatRunKey,
  fontSizeLabels,
  formatTokens,
  injectionPolicyPresentation,
  memberPages, navGroups,
  pageTitles,
  persistLastActiveUser,
  readLastActiveUser,
  resolveCurrentUser,
  sessionLabel,
  slashCommands,
  type ConversationCommandAction,
} from './appShellConfig'
export * from './appShellConfig'
export type * from './appShellTypes'

function SidebarNavLink({ to, icon, label, collapsed, count }: {
  to: string; icon: string; label: string; collapsed: boolean; count?: number
}) {
  const { iconKey, playing, replay } = useIconReplay()

  return <NavLink to={to} aria-label={label} title={collapsed ? label : undefined}
    className={({ isActive }) => `nav-item${isActive ? ' is-active' : ''}`}
    data-icon-playing={playing || undefined}
    onClick={event => {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
      replay()
    }}>
    <ReferenceIcon key={iconKey} name={icon === 'store' ? 'package' : icon} /><span className="nav-label">{label}</span>
    {count ? <span className="nav-count">{count}</span> : null}
  </NavLink>
}

export function AppShell() {
  useLanguage()
  const location = useLocation()
  const navigate = useNavigate()
  const [params, setParams] = useSearchParams()
  const ui = useUiStore()
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false)
  const [narrowScreen, setNarrowScreen] = useState(() => window.innerWidth <= 900)
  useEffect(() => {
    const update = () => setNarrowScreen(window.innerWidth <= 900)
    window.addEventListener('resize', update)
    return () => window.removeEventListener('resize', update)
  }, [])
  useEffect(() => { setMobileSidebarOpen(false) }, [location.pathname, location.search])
  useEffect(() => {
    if (!mobileSidebarOpen) return
    const close = (event: KeyboardEvent) => { if (event.key === 'Escape') setMobileSidebarOpen(false) }
    window.addEventListener('keydown', close)
    return () => window.removeEventListener('keydown', close)
  }, [mobileSidebarOpen])
  const queryClient = useQueryClient()
  const clientId = useMemo(() => getPageClientId(), [])
  const [sessionTransitioning, setSessionTransitioning] = useState(false)
  const creatingSessionRef = useRef<{ user: string; session: string; promise: Promise<string | undefined> } | null>(null)
  const createdLeaseRef = useRef<{ user: string; session: string; until: number } | null>(null)
  const authStatus = queryClient.getQueryData<AuthStatusResponse>(['auth-status'])
  const isMember = authStatus?.role === 'member'
  const usersQuery = useQuery({ queryKey: ['users'], queryFn: ({ signal }) => getUsers(signal) })
  const healthQuery = useQuery({ queryKey: ['health'], queryFn: ({ signal }) => getHealth(signal), refetchInterval: 30_000 })
  const versionQuery = useQuery({ queryKey: ['version'], queryFn: ({ signal }) => getVersion(signal), staleTime: 60_000 })
  const [rememberedUser, setRememberedUser] = useState(readLastActiveUser)
  const user = isMember ? authStatus.profile || '' : resolveCurrentUser(params.get('user') || '', rememberedUser || authStatus?.profile || '', usersQuery.data?.users)
  const sessionId = params.get('session') || ''
  const compressionStatus = useCompressionStatus((state) => state.entries[chatRunKey(user, sessionId)])
  const newUserTab = params.get('new_session') === '1' && !sessionId
  const [missingSession, setMissingSession] = useState(false)
  const [sessionAccess, setSessionAccess] = useState<{ key: string; kind: SessionAccess['kind'] }>()
  const [reopening, setReopening] = useState<{ key: string; pending: boolean; failed?: boolean }>()
  const presenceRef = useRef<ReturnType<typeof watchWebSession> | null>(null)
  const conversationKey = chatRunKey(user, sessionId)
  const access = sessionAccess?.key === conversationKey ? sessionAccess.kind : 'checking'
  const sessionReady = Boolean(sessionId && access === 'open')
  const sessionReadable = sessionReady || access === 'closed' || access === 'readable'
  useEffect(() => {
    setMissingSession(false)
    setSessionTransitioning(false)
  }, [user])
  const sessionsQuery = useQuery({
    queryKey: ['sessions', user],
    queryFn: () => getSessions(user),
    enabled: Boolean(user),
  })
  const webSessions = (sessionsQuery.data?.sessions ?? []).filter(
    (session) => (session.source || 'web') === 'web',
  )
  const activeSessionQuery = useQuery({
    queryKey: ['active-session', user, clientId, newUserTab ? 'new-tab' : 'restore'],
    queryFn: ({ signal }) => newUserTab ? createSession(user, clientId) : restoreWebSession(user, clientId, signal),
    enabled: Boolean(user) && !sessionId && !sessionTransitioning,
    staleTime: newUserTab ? Infinity : 0,
    retry: newUserTab ? false : undefined,
    refetchOnWindowFocus: !newUserTab,
    refetchOnReconnect: !newUserTab,
  })
  const providerConfigSaving = useIsMutating(providerSaveFilter(user)) > 0
  const overviewQuery = useQuery({
    queryKey: ['overview', user, sessionId],
    queryFn: ({ signal }) => getOverview(user, sessionId, signal),
    enabled: Boolean(user && sessionId && !providerConfigSaving),
    staleTime: 15_000,
    refetchInterval: 30_000,
  })
  const refreshOverview = () => {
    if (!queryClient.isMutating(providerSaveFilter(user))) void overviewQuery.refetch()
  }
  const overviewProvider = overviewQuery.data?.provider
  const [modelMenuOpen, setModelMenuOpen] = useState(false)
  const providerCapabilitiesQuery = useQuery({
    queryKey: ['provider-model-capabilities', user, overviewProvider?.model || '', overviewProvider?.base_url || ''],
    queryFn: ({ signal }) => getKemoModelCapabilities(user, overviewProvider?.model || '', false, signal),
    enabled: Boolean(
      user
        && !providerConfigSaving
        && (location.pathname !== '/status' || modelMenuOpen)
        && overviewProvider?.type === 'kemo'
        && overviewProvider.configured
        && overviewProvider.model,
    ),
    staleTime: 300_000,
    refetchInterval: 240_000,
    retry: false,
  })
  useEffect(() => {
    // Capability reads update the server's budget cache. Refresh the bound
    // overview once per read, including when it already has a fallback value.
    if (!sessionId || sessionTransitioning) return
    const declared = providerCapabilitiesQuery.data
    if (!declared || declared.model !== overviewProvider?.model) return
    const declaresLimits = [declared.capabilities?.limits, declared.capabilities?.extensions.limits]
      .some(limits => typeof limits?.max_input_tokens === 'number'
        || typeof limits?.context_window === 'number' || typeof limits?.max_output_tokens === 'number')
    const current = queryClient.getQueryData<OverviewResponse>(['overview', user, sessionId])
    const tokens = current?.context_snapshot ?? current?.context_window?.tokens
    const hadDeclaredLimits = tokens?.input_limit_source === 'max_input_tokens'
      || tokens?.input_limit_source === 'context_window' || tokens?.context_window_source === 'model'
      || typeof tokens?.request_output_limit_tokens === 'number'
    if (!declaresLimits && !hadDeclaredLimits) return
    void queryClient.invalidateQueries({ queryKey: ['overview', user, sessionId] })
  }, [queryClient, user, sessionId, sessionTransitioning, overviewProvider?.model, overviewProvider?.base_url,
    providerCapabilitiesQuery.data, providerCapabilitiesQuery.dataUpdatedAt])
  const preferencesQuery = useQuery({
    queryKey: ['preferences', user],
    queryFn: () => getPreferences(user),
    enabled: Boolean(user),
    staleTime: 60_000,
  })
  const reasoningEffortMutation = useMutation({
    mutationKey: ['provider-config', user],
    mutationFn: ({ targetUser, reasoningEffort }: { targetUser: string; reasoningEffort: ReasoningEffort }) => saveUserConfig(queryClient, targetUser, {
      provider: { reasoning_effort: reasoningEffort },
    }),
  })

  const [fontSizeMenuOpen, setFontSizeMenuOpen] = useState(false)
  const [commandOpen, setCommandOpen] = useState(false)
  const [commandQuery, setCommandQuery] = useState('')
  const [commandMode, setCommandMode] = useState<'main' | 'slash'>('main')
  const [historyDrawerOpen, setHistoryDrawerOpen] = useState(false)
  const [historySwitchingSessionId, setHistorySwitchingSessionId] = useState('')
  const [historySwitchError, setHistorySwitchError] = useState('')
  const [logoutPending, setLogoutPending] = useState(false)
  const [avatarRevision, setAvatarRevision] = useState(0)
  const locationRef = useRef(location)
  const sessionChannelRef = useRef<ReturnType<typeof createSessionChannel> | null>(null)
  const fontSizeRef = useRef<HTMLDivElement>(null)
  const modelMenuRef = useRef<HTMLDivElement>(null)
  const commandInputRef = useRef<HTMLInputElement>(null)
  const historyBrowser = useHistoryBrowser(user, historyDrawerOpen, sessionsQuery)
  const { archiveDate: historyArchiveDate, setArchiveDate: setHistoryArchiveDate,
    loadingMore: historyLoadingMore, query: historyQuery } = historyBrowser
  const historySessionsData = historyQuery.data

  locationRef.current = location
  const {
    userRef, sessionIdRef, chatRuns, chatRunning, chatStopping, chatRunId, chatRunSessionId, chatRunToken,
    refreshChatRun, persistedRunStatus, runStatusChecking,
    beginChatRun, updateChatRunItems, queueNextTurnMessage, setNextTurnMessageStatus,
    removeNextTurnMessage, finishChatRun, reorderNextTurnMessages, clearChatRun, restoreChatRun,
    setChatRunning, setChatRunId, setChatAbortController, setChatStopping, abortChatRun,
  } = useChatRunRegistry(user, sessionId)

  useEffect(() => {
    document.documentElement.dataset.theme = ui.theme
    document.documentElement.dataset.fontSize = ui.fontSize
    document.documentElement.dataset.fontsize = ui.fontSize === 'small' ? 'compact' : ui.fontSize === 'large' ? 'large' : 'default'
  }, [ui.theme, ui.fontSize])

  useEffect(() => {
    if (!user || !usersQuery.data?.users.some((item) => item.name === user)) return
    persistLastActiveUser(user)
    if (rememberedUser !== user) setRememberedUser(user)
  }, [rememberedUser, user, usersQuery.data?.users])

  useLayoutEffect(() => {
    useUiStore.getState().activateLanguage(user)
    useKnowledgeClipboard.getState().activateUser(user)
  }, [user])

  useEffect(() => {
    if (!preferencesQuery.data || preferencesQuery.data.user !== user) return
    ui.setTheme(preferencesQuery.data.appearance.theme)
    ui.setFontSize(preferencesQuery.data.appearance.font_size)
    ui.setLanguage(normalizeLanguage(preferencesQuery.data.appearance.language), user)
    // The store setters persist local cache; the API remains the source for new devices.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [preferencesQuery.data, user])

  useEffect(() => {
    const handler = (event: MouseEvent) => {
      const target = event.target as Node
      if (fontSizeRef.current && !fontSizeRef.current.contains(target)) setFontSizeMenuOpen(false)
      // 思考选项 portal 到 body，仍属于当前模型卡；点击选项不能提前卸载它。
      const reasoningId = modelMenuRef.current?.querySelector('[role="combobox"]')?.getAttribute('aria-controls')
      const reasoningPopover = reasoningId ? document.getElementById(reasoningId) : null
      if (modelMenuRef.current && !modelMenuRef.current.contains(target)
        && !reasoningPopover?.contains(target)) setModelMenuOpen(false)
    }
    document.addEventListener('mousedown', handler)
    return () => document.removeEventListener('mousedown', handler)
  }, [])

  useEffect(() => {
    const handler = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
        event.preventDefault()
        setHistoryDrawerOpen(false)
        ui.setDrawerOpen(false)
        setCommandOpen((value) => !value)
      }
      if (event.key === 'Escape') {
        setCommandOpen(false)
        setHistoryDrawerOpen(false)
        setFontSizeMenuOpen(false)
        setModelMenuOpen(false)
        ui.setDrawerOpen(false)
      }
    }
    document.addEventListener('keydown', handler)
    return () => document.removeEventListener('keydown', handler)
  }, [ui])

  useEffect(() => {
    if (commandOpen) requestAnimationFrame(() => commandInputRef.current?.focus())
    else {
      setCommandQuery('')
      setCommandMode('main')
    }
  }, [commandOpen])

  useEffect(() => {
    if (!historyDrawerOpen) return
    const sessions = historySessionsData?.sessions ?? []
    const hasPendingSummary = sessions.some(
      (session) => ['queued', 'processing'].includes(session.summary_status || ''),
    )
    let delay = hasPendingSummary ? 2_000 : 0
    if (!delay) {
      const failed = sessions.filter(
        (session) => ['failed', 'retry_wait'].includes(session.summary_status || ''),
      )
      if (!failed.length) return
      const retryTimes = failed
        .map((session) => Date.parse(session.summary_retry_at || ''))
        .filter((value) => Number.isFinite(value))
      const nextRetryAt = retryTimes.length ? Math.min(...retryTimes) : Date.now() + 30_000
      delay = Math.min(30_000, Math.max(2_000, nextRetryAt - Date.now() + 1_500))
    }
    const timer = window.setTimeout(() => {
      void historyQuery.refetch()
    }, delay)
    return () => window.clearTimeout(timer)
  }, [historyQuery.refetch, historyDrawerOpen, historySessionsData?.sessions])

  useEffect(() => {
    const refreshAvatar = (event: Event) => {
      const updatedUser = (event as CustomEvent<{ user?: string }>).detail?.user
      if (!updatedUser || updatedUser === user) setAvatarRevision(Date.now())
    }
    window.addEventListener(AVATAR_UPDATED_EVENT, refreshAvatar)
    return () => window.removeEventListener(AVATAR_UPDATED_EVENT, refreshAvatar)
  }, [user])

  const withContext = (path: string, nextSession = sessionId) => {
    const next = new URLSearchParams()
    if (user) next.set('user', user)
    if (nextSession) next.set('session', nextSession)
    const query = next.toString()
    return query ? `${path}?${query}` : path
  }

  const setUser = (nextUser: string) => {
    if (chatRunning || nextUser === user) return
    persistLastActiveUser(nextUser)
    setRememberedUser(nextUser)
    const next = new URLSearchParams()
    next.set('user', nextUser)
    setParams(next)
  }

  const setSessionId = (nextSession: string, moveDraft = true) => {
    if (userRef.current !== user) return
    const current = locationRef.current
    const next = new URLSearchParams(current.search)
    if (user) next.set('user', user)
    if (moveDraft && nextSession && !next.get('session')) {
      useChatDraftStore.getState().moveDraft(chatDraftKey(user, ''), chatDraftKey(user, nextSession))
    }
    if (nextSession) next.delete('new_session')
    if (nextSession) next.set('session', nextSession)
    else next.delete('session')
    navigate({ pathname: current.pathname, search: `?${next}`, hash: current.hash }, { replace: true })
  }

  const detachSession = () => {
    setSessionTransitioning(true)
    queryClient.removeQueries({ queryKey: ['active-session', user, clientId] })
    setSessionId('')
  }

  useEffect(() => {
    // The router can commit after a local state update. Keep automatic restore
    // paused until the new session is actually present in the URL.
    if (sessionId) setSessionTransitioning(false)
  }, [sessionId])

  const notifySessionDeleted = (deletedSessionId: string) => {
    if (!user || !deletedSessionId) return
    forgetSession(user, deletedSessionId)
    sessionChannelRef.current?.post({
      type: 'session-deleted',
      user,
      sessionId: deletedSessionId,
      clientId,
    })
  }

  useEffect(() => {
    const active = activeSessionQuery.data?.session?.session_id
    if (!sessionId && !sessionTransitioning && !chatRunning && active
      && activeSessionQuery.isSuccess && !activeSessionQuery.isFetching) {
      if (newUserTab) {
        const result = activeSessionQuery.data!
        cacheCreatedSession(queryClient, result)
        if (hasCreatedSessionLease(result, user, clientId)) {
          createdLeaseRef.current = { user, session: active, until: Date.now() + 15_000 }
        }
        const next = new URLSearchParams(locationRef.current.search)
        next.delete('new_session')
        next.set('user', user)
        next.set('session', active)
        setParams(next, { replace: true })
        void queryClient.invalidateQueries({ queryKey: ['sessions', user] })
      } else {
        setSessionId(active, false)
        void queryClient.invalidateQueries({ queryKey: ['sessions', user] })
      }
    }
  }, [activeSessionQuery.data?.session?.session_id, activeSessionQuery.isSuccess, activeSessionQuery.isFetching,
    chatRunning, sessionId, sessionTransitioning, user, newUserTab])

  useEffect(() => {
    if (!user || !sessionId) return
    const proof = createdLeaseRef.current
    const leaseProven = proof?.user === user && proof.session === sessionId && proof.until > Date.now()
    createdLeaseRef.current = null
    setSessionAccess({ key: conversationKey, kind: 'checking' })
    setMissingSession(false)
    setReopening(undefined)
    // A discarded tab loads a new document, with a new client ID and no prior
    // creation proof. It takes this same URL-first recovery path.
    const presence = watchWebSession({
      user, sessionId, clientId, leaseProven,
      isCurrent: () => userRef.current === user && sessionIdRef.current === sessionId,
      onAccess: (state, updateLatest) => {
        setSessionAccess(current => current?.key === conversationKey && current.kind === state.kind
          ? current : { key: conversationKey, kind: state.kind })
        if ('history' in state) {
          const key = chatHistoryKey(user, sessionId)
          if (queryClient.getQueryData(key)) {
            // Keep the loaded pages until the existing paginator refetches them.
            void queryClient.invalidateQueries({ queryKey: key, exact: true })
          } else {
            queryClient.setQueryData<InfiniteData<HistoryResponse>>(key, { pages: [state.history], pageParams: [undefined] })
          }
        }
        if (state.kind === 'open' || state.kind === 'closed' || state.kind === 'readable') {
          rememberSession(user, sessionId, updateLatest)
        } else if (state.kind === 'missing') {
          forgetSession(user, sessionId)
          setMissingSession(true)
          queryClient.removeQueries({ queryKey: ['active-session', user, clientId] })
          queryClient.removeQueries({ queryKey: ['history', user, sessionId] })
          queryClient.removeQueries({ queryKey: ['overview', user, sessionId] })
          void queryClient.invalidateQueries({ queryKey: ['sessions', user] })
          void queryClient.invalidateQueries({ queryKey: ['history-sessions', user] })
          setSessionTransitioning(true)
          setSessionId('')
        }
      },
      onResume: () => {
        void queryClient.invalidateQueries({ queryKey: chatHistoryKey(user, sessionId), exact: true })
        refreshChatRun()
      },
    })
    presenceRef.current = presence
    return () => {
      if (presenceRef.current === presence) presenceRef.current = null
      presence.dispose()
    }
  }, [clientId, sessionId, user])

  const continueArchivedSession = async () => {
    const presence = presenceRef.current
    if (access !== 'closed' || !presence || reopening?.pending) return
    const current = () => presenceRef.current === presence && userRef.current === user && sessionIdRef.current === sessionId
    setReopening({ key: conversationKey, pending: true })
    try {
      await reopenSession(user, sessionId)
      if (!current()) return
      const checked = await presence.recheck()
      void queryClient.invalidateQueries({ queryKey: ['sessions', user] })
      void queryClient.invalidateQueries({ queryKey: ['history-sessions', user] })
      if (!current()) return
      if (checked === 'open') sessionChannelRef.current?.post({ type: 'session-updated', user, sessionId, clientId })
      setReopening(checked === 'closed' ? { key: conversationKey, pending: false, failed: true } : undefined)
    } catch (error) {
      if (!current()) return
      // A sibling tab may have reopened the same archive while we were waiting.
      const checked = error instanceof ApiError && (error.status === 404 || error.status === 409)
        ? await presence.recheck() : undefined
      if (current()) setReopening(checked === 'open' ? undefined : {
        key: conversationKey, pending: false, failed: true,
      })
    }
  }

  useEffect(() => {
    const channel = createSessionChannel((event) => {
      if (event.type === 'session-updated') {
        void queryClient.invalidateQueries({ queryKey: ['sessions', event.user] })
        void queryClient.invalidateQueries({ queryKey: ['history-sessions', event.user] })
        if (event.user === userRef.current && event.sessionId === sessionIdRef.current && event.clientId !== clientId) {
          void presenceRef.current?.recheck()
        }
        return
      }
      if (event.clientId === clientId || event.user !== userRef.current) return
      if (sessionIdRef.current === event.sessionId) {
        void presenceRef.current?.recheck()
        return
      }
      forgetSession(event.user, event.sessionId)
      queryClient.removeQueries({ queryKey: ['history', event.user, event.sessionId] })
      void queryClient.invalidateQueries({ queryKey: ['sessions', event.user] })
      void queryClient.invalidateQueries({ queryKey: ['history-sessions', event.user] })
      void queryClient.invalidateQueries({ queryKey: ['overview', event.user] })
    })
    sessionChannelRef.current = channel
    return () => {
      sessionChannelRef.current = null
      channel.close()
    }
  }, [clientId, navigate, queryClient])

  const refreshSessions = async () => (await sessionsQuery.refetch()).data

  const createNewSession = (): Promise<string | undefined> => {
    if (!user) return Promise.resolve(undefined)
    const requestedUser = user
    const requestedSession = sessionIdRef.current
    const pending = creatingSessionRef.current
    if (pending?.user === requestedUser && pending.session === requestedSession) return pending.promise
    setSessionTransitioning(true)
    const create = async () => {
      try {
        const result = await createSession(requestedUser, clientId)
        const current = locationRef.current
        const next = new URLSearchParams(current.search)
        const currentUser = next.get('user') || userRef.current
        if (currentUser === requestedUser && sessionIdRef.current === requestedSession) {
          cacheCreatedSession(queryClient, result)
          if (hasCreatedSessionLease(result, requestedUser, clientId)) {
            createdLeaseRef.current = { user: requestedUser, session: result.session.session_id, until: Date.now() + 15_000 }
          }
          next.set('user', requestedUser)
          next.delete('new_session')
          next.set('session', result.session.session_id)
          navigate({ pathname: current.pathname, search: `?${next.toString()}`, hash: current.hash }, { replace: true })
        }
        // The new URL starts its own overview query; never queue an old/unbound
        // refresh in front of the first history/lease requests.
        void queryClient.invalidateQueries({ queryKey: ['sessions', requestedUser] })
        return result.session.session_id
      } catch (error) {
        if (userRef.current === requestedUser && sessionIdRef.current === requestedSession && requestedSession) setSessionTransitioning(false)
        throw error
      }
    }
    const promise = create()
    const operation = { user: requestedUser, session: requestedSession, promise }
    creatingSessionRef.current = operation
    const clear = () => { if (creatingSessionRef.current === operation) creatingSessionRef.current = null }
    void promise.then(clear, clear)
    return promise
  }

  const runCommand = (action: () => void) => {
    setCommandOpen(false)
    action()
  }

  const openContextDrawer = () => {
    setCommandOpen(false)
    setHistoryDrawerOpen(false)
    ui.setDrawerOpen(true)
  }

  const openHistoryDrawer = () => {
    setCommandOpen(false)
    ui.setDrawerOpen(false)
    setHistorySwitchError('')
    setHistoryDrawerOpen(true)
    void sessionsQuery.refetch()
  }

  const selectHistorySession = async (targetSessionId: string) => {
    if (!user || historySwitchingSessionId) return
    if (targetSessionId === sessionId) {
      setHistoryDrawerOpen(false)
      navigate(withContext('/chat', targetSessionId))
      return
    }
    setHistorySwitchingSessionId(targetSessionId)
    setHistorySwitchError('')
    try {
      const currentSession = sessionsQuery.data?.sessions.find(
        (session) => (session.source || 'web') === 'web' && session.session_id === sessionId,
      )
      if (sessionReady && !chatRunning && currentSession?.state !== 'closed') {
        await closeSession(user, sessionId, clientId)
      }
      setHistoryDrawerOpen(false)
      navigate(withContext('/chat', targetSessionId))
      void sessionsQuery.refetch()
    } catch (error) {
      setHistorySwitchError(error instanceof Error ? error.message : '保存当前对话或切换历史对话失败')
    } finally {
      setHistorySwitchingSessionId('')
    }
  }

  const deleteHistorySession = async (targetSessionId: string) => {
    if (!user) throw new Error('当前没有可用用户')
    if (chatRunning && targetSessionId === sessionId) throw new Error('当前对话正在运行，暂时不能删除')
    await deleteSession(user, targetSessionId, clientId)
    notifySessionDeleted(targetSessionId)
    queryClient.removeQueries({ queryKey: ['history', user, targetSessionId] })
    queryClient.removeQueries({ queryKey: ['history-session-tags', user, 'web', targetSessionId] })
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['sessions', user] }),
      queryClient.invalidateQueries({ queryKey: ['history-sessions', user] }),
      queryClient.invalidateQueries({ queryKey: ['history-tags', user] }),
      queryClient.invalidateQueries({ queryKey: ['overview', user] }),
    ])
    if (targetSessionId === sessionId) {
      queryClient.removeQueries({ queryKey: ['active-session', user, clientId] })
      setSessionId('')
    }
  }

  const refreshHistoryMetadata = async () => {
    sessionChannelRef.current?.post({ type: 'session-updated', user, sessionId: '', clientId })
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['sessions', user] }),
      queryClient.invalidateQueries({ queryKey: ['history-sessions', user] }),
    ])
  }
  const markHistorySession = async (session: SessionSummary, changes: { pinned?: boolean; favorite?: boolean }) => {
    if (!user) throw new Error('当前没有可用用户')
    await patchSessionMarks(user, session, changes)
    await refreshHistoryMetadata()
  }
  const renameHistorySession = async (target: string, title: string) => {
    if (!user) throw new Error('当前没有可用用户')
    await renameSession(user, target, title)
    await refreshHistoryMetadata()
  }

  const retryHistorySummary = async (targetSessionId: string) => {
    if (!user) throw new Error('当前没有可用用户')
    await retrySessionSummary(user, targetSessionId)
    await Promise.all([
      sessionsQuery.refetch(),
      queryClient.invalidateQueries({ queryKey: ['history-sessions', user] }),
    ])
  }

  const deleteAllHistorySessions = async () => {
    if (!user) throw new Error('当前没有可用用户')
    if (chatRunning) throw new Error('当前对话正在运行，暂时不能删除全部历史对话')
    await deleteAllSessions(user, clientId)
    forgetSession(user)
    queryClient.removeQueries({ queryKey: ['history', user] })
    queryClient.removeQueries({ queryKey: ['readonly-history', user] })
    queryClient.removeQueries({ queryKey: ['history-session-tags', user] })
    queryClient.removeQueries({ queryKey: ['active-session', user] })
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ['sessions', user] }),
      queryClient.invalidateQueries({ queryKey: ['history-sessions', user] }),
      queryClient.invalidateQueries({ queryKey: ['history-tags', user] }),
      queryClient.invalidateQueries({ queryKey: ['overview', user] }),
    ])
    if (sessionId) setSessionId('')
  }

  const logout = async () => {
    if (logoutPending) return
    setLogoutPending(true)
    try {
      await logoutAuth()
      useKnowledgeClipboard.getState().clear()
      queryClient.removeQueries({
        predicate: (query) => query.queryKey[0] !== 'auth-status',
      })
      await queryClient.invalidateQueries({ queryKey: ['auth-status'] })
    } finally {
      setLogoutPending(false)
    }
  }

  const dispatchConversationCommand = (action: ConversationCommandAction) => {
    window.dispatchEvent(new CustomEvent<ConversationCommandAction>(CONVERSATION_COMMAND_EVENT, { detail: action }))
  }
  const conversationCommands = useMemo(() => [
    { id: 'new', label: tr('直接新建对话'), detail: tr('不等待保存或关闭，旧对话由后台空闲回收处理'), keywords: 'new conversation 直接 新建 多窗口', icon: 'newChat', action: () => dispatchConversationCommand('new') },
    { id: 'save', label: '保存此对话，创建新对话', detail: '提取记忆、保存当前归档并开启新上下文', keywords: 'save new conversation 保存 新建', icon: 'save', action: () => dispatchConversationCommand('save') },
    { id: 'clear', label: '清空此对话', detail: '删除当前归档，然后创建一个新对话', keywords: 'clear delete conversation 清空 删除', icon: 'trash', tone: 'danger', action: () => dispatchConversationCommand('clear') },
    { id: 'compress', label: '手动进行一次上下文压缩', detail: '按有效历史 Token 压缩，RAW 原文完整保留', keywords: 'compress context token 压缩 上下文', icon: 'compress', action: () => dispatchConversationCommand('compress') },
    { id: 'retry', label: '重新发送一次消息', detail: '撤销上一轮并重放原消息，不增加对话轮数', keywords: 'retry regenerate resend 重新发送 重新生成', icon: 'refresh', action: () => dispatchConversationCommand('retry') },
  ], [])
  const navigationCommands = useMemo(() => [
    { id: 'chat', label: '打开对话', detail: '回到当前聊天与消息输入界面', keywords: 'chat conversation 对话', action: () => navigate(withContext('/chat')) },
    { id: 'tasks', label: '查看任务中枢', detail: '计划、Cron 与执行记录', keywords: 'task plan cron 任务', action: () => navigate(withContext('/tasks')) },
    { id: 'knowledge', label: '查询文件知识库', detail: '用户、共享与全局知识文件', keywords: 'knowledge file search 知识库', action: () => navigate(withContext('/knowledge')) },
    { id: 'memory', label: '打开记忆管理', detail: '查看和管理全部记忆层级', keywords: 'memory improve 记忆', action: () => navigate(withContext('/memory')) },
    { id: 'agents', label: '查看子智能体', detail: '内置与用户子代理', keywords: 'agents subagent 子智能体', action: () => navigate(withContext('/agents')) },
    { id: 'skills', label: '查看工具与技能', detail: '工具与技能注册来源', keywords: 'skills tools 技能 工具', action: () => navigate(withContext('/skills')) },
    { id: 'sense', label: '查看全局感知', detail: '感知来源与注入闸门', keywords: 'sense perception 感知', action: () => navigate(withContext('/sense')) },
    { id: 'expand', label: '查看拓展库存', detail: '用户、共享与全局拓展模块', keywords: 'expand extensions 拓展', action: () => navigate(withContext('/expand')) },
    { id: 'files', label: '浏览文件空间', detail: '上传文件、生成产物与临时目录', keywords: 'files upload download tmp 文件', action: () => navigate(withContext('/files')) },
    { id: 'messages', label: '查看外部消息', detail: '身份绑定与传输插件', keywords: 'message transport 外部消息', action: () => navigate(withContext('/messages')) },
    { id: 'status', label: '打开运行状态', detail: '上下文、Provider 与后台组件', keywords: 'runtime status context 运行状态', action: () => navigate(withContext('/status')) },
    { id: 'settings', label: '打开配置', detail: 'Provider、上下文、权限与运行限制', keywords: 'settings config provider 配置', action: () => navigate(withContext('/settings')) },
    { id: 'profile', label: '编辑用户资料', detail: '头像、用户人格与全局人格', keywords: 'profile avatar soul 身份 人格', action: () => navigate(withContext('/profile')) },
  ], [navigate, sessionId, user])
  const normalizedCommandQuery = commandQuery.trim().toLocaleLowerCase()
  const matchesCommand = (command: { label: string; detail: string; keywords: string }) => (
    !normalizedCommandQuery
    || `${command.label} ${command.detail} ${command.keywords}`.toLocaleLowerCase().includes(normalizedCommandQuery)
  )
  const filteredConversationCommands = conversationCommands.filter(matchesCommand)
  const filteredNavigationCommands = navigationCommands.filter(command => (!isMember || memberPages.has('/' + command.id)) && matchesCommand(command))
  const showSlashCommand = !normalizedCommandQuery || `查看斜杠指令 cli 外部消息 slash / 命令 参考`.toLocaleLowerCase().includes(normalizedCommandQuery)
  const filteredSlashCommands = slashCommands.filter((item) => !normalizedCommandQuery || `${item.command} ${item.description}`.toLocaleLowerCase().includes(normalizedCommandQuery))

  const overview = overviewQuery.data
  const contextWindow = overview?.context_window
  const hasContextSnapshot = overview?.context_snapshot !== undefined
  const contextTokens = hasContextSnapshot ? overview?.context_snapshot : contextWindow?.tokens
  const contextAvailable = hasContextSnapshot
    ? Boolean(overview?.context_snapshot?.available)
    : Boolean(contextWindow?.tokens && contextWindow.tokens.source !== 'unavailable')
  const contextTotal = Number(contextTokens?.total_tokens ?? 0)
  const contextLimit = Number(contextTokens?.capacity_tokens ?? 0)
  const contextPercent = Number(contextTokens?.percent ?? 0)
  const runtimeInputLimit = contextAvailable ? contextTokens?.input_limit_tokens : undefined
  const runtimeThreshold = contextAvailable ? contextTokens?.compression_threshold : undefined
  const runtimeInputPercent = runtimeInputLimit ? contextTotal * 100 / runtimeInputLimit : 0
  const runtimeTriggerPercent = runtimeInputLimit && runtimeThreshold != null
    ? runtimeThreshold * 100 / runtimeInputLimit : undefined
  const runtimeCompressionPercent = !contextAvailable || contextTokens?.compression_ratio === undefined
    ? undefined : contextTokens.compression_ratio * 100
  const runtimeLimitSource = !contextAvailable ? tr('暂不可用') : contextTokens?.input_limit_source === 'max_input_tokens'
    ? '模型最大输入' : contextTokens?.input_limit_source === 'context_window'
      ? '模型上下文窗口' : contextTokens?.input_limit_source === 'configuration'
        ? contextTokens.capability_unknown ? '模型容量未知 · 配置兜底' : '配置兜底' : tr('暂不可用')
  const formatRuntimeTokens = (value: number | null | undefined) => (
    contextAvailable && value != null ? value.toLocaleString(ui.language) : '—'
  )
  const cacheHitRateValue = overview?.context.usage.cache_hit_rate
  const cacheHitRate = typeof cacheHitRateValue === 'number'
    && Number.isFinite(cacheHitRateValue)
    && cacheHitRateValue >= 0
    && cacheHitRateValue <= 1
    ? new Intl.NumberFormat(ui.language, { style: 'percent', maximumFractionDigits: 1 }).format(cacheHitRateValue)
    : '—'
  const perceptionInjection = injectionPolicyPresentation(
    contextWindow?.injection_policy?.perception,
  )
  const expandInjection = injectionPolicyPresentation(
    contextWindow?.injection_policy?.expand,
  )
  const provider = overview?.provider
  const kemoReasoning = providerCapabilitiesQuery.data?.capabilities.reasoning
  const kemoReasoningOptions = kemoReasoning?.supported
    ? reasoningEffortOptionsFor(kemoReasoning.efforts)
    : []
  const kemoReasoningAvailable = kemoReasoningOptions.length > 0
  const configuredReasoningEffort = reasoningEffortMutation.isPending && reasoningEffortMutation.variables?.targetUser === user
    ? reasoningEffortMutation.variables?.reasoningEffort
    : provider?.reasoning_effort
  const displayedReasoningEffort = provider?.type === 'kemo' && kemoReasoningAvailable
    ? selectReasoningEffort(configuredReasoningEffort, kemoReasoning!.efforts)!
    : provider?.type === 'kemo'
      ? normalizeKemoReasoningEffort(configuredReasoningEffort)
      : normalizeReasoningEffort(configuredReasoningEffort)
  const displayedReasoningLabel = provider?.type !== 'kemo'
    ? reasoningEffortLabel(displayedReasoningEffort)
    : kemoReasoningAvailable
      ? reasoningEffortLabel(displayedReasoningEffort)
      : providerCapabilitiesQuery.isPending
        ? '读取能力中'
        : '推理未启用'
  const reasoningPolicy = providerCapabilitiesQuery.data?.capabilities.extensions.reasoning_policy
  const reasoningCapabilityNotice = providerCapabilitiesQuery.data?.warning
    || (reasoningPolicy?.collapsed ? '此模型的部分思考档位会映射到相同的上游强度。' : '')
  // 顶栏与输入坞共用能力缓存和保存合同，不创建第二套模型配置状态。
  const reasoningControl = {
    value: displayedReasoningEffort,
    options: provider?.type === 'kemo' ? kemoReasoningOptions : provider?.type === 'chat' ? reasoningEffortOptions : [],
    disabled: isMember || providerConfigSaving,
    emptyLabel: provider?.type === 'kemo' && providerCapabilitiesQuery.isFetching ? tr('读取能力中…') : tr('模型未声明推理档位'),
    notice: reasoningCapabilityNotice,
    error: reasoningEffortMutation.isError && reasoningEffortMutation.variables?.targetUser === user
      ? tr('思考强度保存失败，请重试。')
      : provider?.type === 'kemo' && providerCapabilitiesQuery.isError ? '模型能力读取失败，请在 Provider 配置中重试。' : undefined,
    onChange: (reasoningEffort: ReasoningEffort) => reasoningEffortMutation.mutate({ targetUser: user, reasoningEffort }),
  }

  const settingsPath = (tab: 'users' | 'provider') => {
    const path = withContext('/settings')
    return `${path}${path.includes('?') ? '&' : '?'}tab=${tab}`
  }

  return (
    <div className={`app-shell ${ui.sidebarCollapsed ? 'sidebar-collapsed' : ''} ${mobileSidebarOpen ? 'mobile-sidebar-open' : ''}`}>
      <AppBackground key={user} user={user} />
      {mobileSidebarOpen && <button className="mobile-nav-backdrop mobile-only" aria-label={tr("关闭导航遮罩")} onClick={() => setMobileSidebarOpen(false)} />}
      <aside className="sidebar" aria-label={tr("主导航")} inert={(narrowScreen || ui.sidebarCollapsed) && !mobileSidebarOpen} aria-hidden={(narrowScreen || ui.sidebarCollapsed) && !mobileSidebarOpen}>
        <div className="sidebar-brand">
          <div className="brand-mark"><KemoLogo /></div>
          <div className="brand-name">kemo-agent</div>
          {versionQuery.data?.version && <span className="badge badge-outline mono">v{versionQuery.data.version}</span>}
          <button className="icon-btn desktop-only" onClick={ui.toggleSidebar}
            aria-label={ui.sidebarCollapsed ? tr('展开侧边栏') : tr('收缩侧边栏')} title={tr("折叠侧栏")}><ReferenceIcon name="panelLeft" /></button>
          <button className="icon-btn mobile-only" onClick={() => setMobileSidebarOpen(false)} aria-label={tr("关闭侧栏")}><X size={18} /></button>
        </div>
        <div className="sidebar-scroll">
          {navGroups.filter(group => !isMember || group.items.some(item => memberPages.has(item.path))).map(group => <div className="sidebar-group" key={group.label}>
            <div className="section-label nav-section-divider" role="separator" aria-label={group.label} />
            {group.items.filter(item => !isMember || memberPages.has(item.path)).map(({ path, label }) => <SidebarNavLink key={path} to={withContext(path)}
              icon={path.slice(1)} label={tr(label)} collapsed={ui.sidebarCollapsed}
              count={path === '/tasks' ? overview?.counts.active_tasks : undefined} />)}
          </div>)}
          {location.pathname === '/chat' && <div className="sidebar-group sidebar-recent-group">
            <div className="section-label">{tr("最近对话")}
              <button className="icon-btn" style={{ width: 20, height: 20, marginLeft: 'auto' }} onClick={openHistoryDrawer}
                aria-label={tr("浏览全部历史")}><ReferenceIcon name="history" small /></button>
            </div>
            <div className="sidebar-session">
              <div className="sidebar-session-list">
                <RecentSessionList sessions={webSessions} activeSessionId={sessionId}
                  switching={Boolean(historySwitchingSessionId)} running={false}
                  onOpen={(target) => { void selectHistorySession(target) }}
                  onMark={markHistorySession} onRename={renameHistorySession} onDelete={deleteHistorySession} />
              </div>
              <button className="btn btn-ghost btn-sm" onClick={openHistoryDrawer}><ReferenceIcon name="history" small />{tr("浏览全部历史")}</button>
            </div>
          </div>}
        </div>
        <div className="sidebar-foot">
          <UserProfileCard username={user || tr('未选择用户')} userPath={authStatus?.actor ? [authStatus.actor, tr(isMember ? '会员' : '主人')].join(' · ') : user ? `users/${user}` : 'users/—'}
            avatarUrl={user ? getUserAvatarUrl(user, avatarRevision) : undefined}
            users={usersQuery.data?.users.map(item => ({ username: item.name, userPath: `users/${item.name}`, avatarUrl: getUserAvatarUrl(item.name, avatarRevision) }))}
            compact={ui.sidebarCollapsed} logoutPending={logoutPending} switchingDisabled={chatRunning}
            switchingDisabledReason="当前对话正在运行，结束或停止后才能切换用户" onSelectUser={setUser}
            newUserTabHref={user ? `/chat?${new URLSearchParams({ user, new_session: '1' })}` : undefined}
            onOpenProfile={isMember ? undefined : () => navigate(withContext('/profile'))} onOpenUserSwitch={isMember ? undefined : () => navigate(settingsPath('users'))}
            onOpenSettings={isMember ? undefined : () => navigate(settingsPath('provider'))} onLogout={authStatus?.enabled ? () => { void logout() } : undefined} />
        </div>
      </aside>
      <div className="app-main">
        <header className="topbar">
          <button className="icon-btn mobile-only" onClick={() => setMobileSidebarOpen(value => !value)} aria-label={tr('切换导航')} aria-expanded={mobileSidebarOpen}><Menu size={18} /></button>
          {ui.sidebarCollapsed && <button className="icon-btn desktop-only" onClick={ui.toggleSidebar} aria-label={tr("展开侧边栏")}><ReferenceIcon name="panelLeft" /></button>}
          <div className="topbar-title">{tr(pageTitles[location.pathname.startsWith('/store/') ? '/store' : location.pathname] || '对话')}
            {location.pathname === '/chat' && <span className="topbar-sub">{webSessions.find(item => item.session_id === sessionId)?.title || tr('新对话')}</span>}
          </div>
          <div className="topbar-actions">
            {location.pathname === '/chat' && compressionStatus
              ? <CompressionStatusIndicator className="topbar-compression-status" status={compressionStatus} />
              : null}
            <button className="status-pill" title={tr('查看上下文与运行状态')} onClick={openContextDrawer}>
              <ReferenceIcon name="gauge" small /><span className="sp-val">{contextAvailable && contextLimit ? `${contextPercent.toFixed(1)}%` : '—'}</span>
              <span className="faint">{contextAvailable && contextLimit ? `${formatTokens(contextTotal)} / ${formatTokens(contextLimit)}` : tr('暂不可用')}</span>
            </button>
            <div className="reference-menu-anchor" ref={modelMenuRef}>
              <button className={`status-pill ${modelStyles.trigger}`} onClick={() => setModelMenuOpen(value => !value)}
                aria-expanded={modelMenuOpen} aria-haspopup="dialog" aria-controls={modelMenuOpen ? 'model-runtime-popover' : undefined} title={tr('模型与思考档位')}>
                <span className={`dot ${provider?.configured ? 'dot-success' : 'dot-warning'}`} /><span className="mono">{provider?.model || tr('未配置模型')}</span>
              </button>
              {modelMenuOpen && <div className={modelStyles.popover} role="dialog" aria-labelledby="model-runtime-title" id="model-runtime-popover">
                <div className={modelStyles.header}>
                  <span id="model-runtime-title"><Bot size={16} />{tr('模型与上下文')}</span>
                  <button className="icon-btn" aria-label={tr('关闭模型与上下文')} onClick={() => setModelMenuOpen(false)}><X size={15} /></button>
                </div>
                <div className={modelStyles.route}>
                  <div className={modelStyles.routeLabel}><span>{tr('当前模型')}</span><span className={modelStyles.protocol}>{provider?.type || tr('未配置')}</span></div>
                  <strong>{provider?.model || tr('未读取模型')}</strong>
                  <small title={provider?.base_url}>{provider?.base_url || tr('未配置兼容端点')}</small>
                </div>
                <div className={modelStyles.reasoning}>
                  <span><BrainCircuit size={15} />{tr('思考强度')}</span>
                  {provider?.type === 'chat' || (provider?.type === 'kemo' && kemoReasoningAvailable)
                    ? <ReasoningEffortSelect ariaLabel={tr('顶部模型思考强度')} variant="compact" value={displayedReasoningEffort}
                        options={provider?.type === 'kemo' ? kemoReasoningOptions : undefined} disabled={isMember || providerConfigSaving}
                        onChange={reasoningEffort => reasoningEffortMutation.mutate({ targetUser: user, reasoningEffort })} />
                    : <small>{providerCapabilitiesQuery.isPending ? tr('读取能力中…') : tr('模型未声明推理档位')}</small>}
                </div>
                {reasoningCapabilityNotice && <p className={modelStyles.notice}>{reasoningCapabilityNotice}</p>}
                {providerCapabilitiesQuery.isError && <div className="banner banner-warning">{tr("模型能力读取失败")}</div>}
                {reasoningEffortMutation.isError && <div className="banner banner-danger" role="alert">{tr("思考强度保存失败，请重试。")}</div>}
                <section className={modelStyles.context} aria-label={tr('当前上下文参数')}>
                  <div className={modelStyles.sectionHeading}><span><CircleGauge size={15} />{tr('上下文运行参数')}</span><small>{tr('Token · 本地估算')}</small></div>
                  <dl className={modelStyles.metrics}>
                    <div className={modelStyles.metric}><dt>{tr('上下文窗口')}</dt><dd>{formatRuntimeTokens(contextTokens?.capacity_tokens)}</dd><small>{tr('全局配置窗口')}</small></div>
                    <div className={modelStyles.metric}><dt>{tr('有效输入上限')}</dt><dd>{formatRuntimeTokens(runtimeInputLimit)}</dd><small>{runtimeLimitSource}</small></div>
                    <div className={`${modelStyles.metric} ${modelStyles.threshold}`}><dt>{tr('自动压缩阈值')}</dt><dd>{formatRuntimeTokens(runtimeThreshold)}</dd><small>{runtimeTriggerPercent === undefined ? tr('暂不可用') : tr('输入容量的 {value}%', { value: Number(runtimeTriggerPercent.toFixed(2)) })}</small></div>
                    <div className={modelStyles.metric}><dt>{tr('历史压缩目标')}</dt><dd>{formatRuntimeTokens(contextTokens?.compression_target_tokens)}</dd><small>{runtimeCompressionPercent === undefined ? tr('暂不可用') : tr('历史保留比例 {value}%', { value: Number(runtimeCompressionPercent.toFixed(2)) })}</small></div>
                  </dl>
                  {contextAvailable && runtimeInputLimit ? <div className={modelStyles.usage}>
                    <div className={modelStyles.usageLabel}><span>{tr('当前输入占用')}</span><strong>{formatRuntimeTokens(contextTotal)} <span>/ {formatRuntimeTokens(runtimeInputLimit)}</span></strong></div>
                    <div className={modelStyles.track} role="progressbar" aria-label={tr('有效输入容量占用')} aria-valuemin={0} aria-valuemax={100}
                      aria-valuenow={Math.min(100, Math.round(runtimeInputPercent))} aria-valuetext={`${formatRuntimeTokens(contextTotal)} / ${formatRuntimeTokens(runtimeInputLimit)} Token`}
                      data-warning={runtimeTriggerPercent !== undefined && runtimeInputPercent >= runtimeTriggerPercent || undefined}>
                      <span style={{ width: `${Math.min(100, runtimeInputPercent)}%` }} />
                      {runtimeTriggerPercent !== undefined && <i style={{ left: `${Math.min(100, runtimeTriggerPercent)}%` }} aria-hidden="true" />}
                    </div>
                    <div className={modelStyles.usageHint}><span>{tr('{value}% · 按有效输入计算', { value: runtimeInputPercent.toFixed(1) })}</span><span>{runtimeThreshold === null ? tr('软压缩暂缓') : runtimeThreshold === undefined ? '—' : contextTotal >= runtimeThreshold ? tr('已到压缩阈值') : tr('距阈值 {value}', { value: formatRuntimeTokens(runtimeThreshold - contextTotal) })}</span></div>
                  </div> : <p className={modelStyles.notice}>{tr('上下文参数暂不可用')}</p>}
                  <dl className={modelStyles.details}>
                    <div><dt>{tr('模型声明窗口')}</dt><dd>{contextAvailable && contextTokens?.context_window_source === 'model' ? formatRuntimeTokens(contextTokens.context_window_tokens) : tr('未声明')}</dd></div>
                    <div><dt>{tr('最低输出预留')}</dt><dd>{formatRuntimeTokens(contextTokens?.output_reserve_tokens)}</dd></div>
                    <div title={tr('已知生成上限按完整输入占用和模型总窗口动态收紧；未声明输出上限时交由上游决定。')}><dt>{tr('可用输出上限')}</dt><dd>{formatRuntimeTokens(contextTokens?.request_output_limit_tokens)}</dd></div>
                  </dl>
                  <p className={modelStyles.note}>{tr('仅压缩历史，固定提示词、工具定义和动态状态另计。目标随当前历史变化，实际摘要可能略高于目标。')}</p>
                </section>
            {!isMember && <div className={modelStyles.footer}><button onClick={() => { setModelMenuOpen(false); navigate(settingsPath('provider')) }}><Settings size={14} />{tr('编辑 Provider 配置')}</button></div>}
              </div>}
            </div>
            <div className="reference-top-divider" />
            {location.pathname === '/chat' && <ConversationFilesPopover user={user} sessionId={sessionId} liveRun={chatRuns[chatRunKey(user, sessionId)]} />}
            <button className="icon-btn" onClick={openHistoryDrawer} aria-label={tr("搜索历史对话")} title={tr("搜索历史对话")}><ReferenceIcon name="search" /></button>
            <div className="reference-menu-anchor" ref={fontSizeRef}>
              <button className="icon-btn" onClick={() => setFontSizeMenuOpen(value => !value)} aria-label={tr("调整界面字号")} title={tr("界面比例")} aria-expanded={fontSizeMenuOpen}><ReferenceIcon name="type" /></button>
              {fontSizeMenuOpen && <div className="menu reference-top-menu" role="menu"><div className="menu-label">{tr("界面字号")}</div>
                {(['small', 'medium', 'large'] as const).map(size => <button className={`menu-item ${ui.fontSize === size ? 'is-active' : ''}`}
                  role="menuitem" key={size} onClick={() => { ui.setFontSize(size); if (user) void patchPreferences(user, { font_size: size }); setFontSizeMenuOpen(false) }}>{tr(fontSizeLabels[size])}{ui.fontSize === size ? ' ✓' : ''}</button>)}
              </div>}
            </div>
            <button className="icon-btn" onClick={() => { const theme = ui.theme === 'dark' ? 'light' : 'dark'; ui.setTheme(theme); if(user) void patchPreferences(user, { theme }) }}
              aria-label={ui.theme === 'dark' ? tr('切换为高级白主题') : tr('切换为高级黑主题')} title={tr("切换主题")}><ReferenceIcon name={ui.theme === 'dark' ? 'sun' : 'moon'} /></button>
            {!isMember && <button className="icon-btn" onClick={() => navigate(withContext('/status'))} aria-label={tr("运行状态")} title={tr("运行诊断")}><ReferenceIcon name="activity" /></button>}
            <WorkspaceLauncher user={user} />
          </div>
        </header>
        <WorkspaceLayout user={user} sessionId={sessionId} isMember={isMember}><main className="reference-outlet">
          {healthQuery.isError && <div className="banner banner-warning" role="status">{tr('Web 后端连接异常，请检查服务。')}</div>}
          {missingSession && <div className={lifecycleStyles.notice}>
            <span role="status">{tr('此对话已被清理或删除。')}</span>
            <button type="button" onClick={openHistoryDrawer}>{tr('查看历史')}</button>
            <button type="button" onClick={() => { void createNewSession().catch(() => setHistorySwitchError(tr('创建对话失败，请重试。'))) }}>{tr('新建会话')}</button>
          </div>}
          {sessionId && access === 'closed' && <div className={lifecycleStyles.notice}>
            <span role="status">{tr('此对话已归档，历史仍可查看')}</span>
            <button type="button" disabled={reopening?.key === conversationKey && reopening.pending}
              onClick={() => { void continueArchivedSession() }}>{tr('继续此对话')}</button>
            {reopening?.key === conversationKey && reopening.failed && <span role="alert">{tr('继续对话失败，请重试。')}</span>}
          </div>}
          {sessionId && (access === 'unverified' || access === 'readable') && <div className={lifecycleStyles.notice}>
            <span role="status">{tr('暂未确认对话可写，已保留原对话。')}</span>
            <button type="button" onClick={() => { void presenceRef.current?.recheck() }}>{tr('重新检查')}</button>
          </div>}
          {ui.languageError && <div className="banner banner-warning" role="alert">{tr('界面语言加载失败，暂时使用简体中文。请刷新页面重试。')}</div>}
          {historySwitchError && <div className="banner banner-danger" role="alert">{historySwitchError}</div>}
          {newUserTab || (location.pathname === '/chat' && !sessionId && !sessionTransitioning
            && (activeSessionQuery.isPending || activeSessionQuery.isFetching || activeSessionQuery.isError
              || Boolean(activeSessionQuery.data?.session?.session_id))) ? <div className={lifecycleStyles.pending} role={activeSessionQuery.isError ? 'alert' : 'status'}>
            {activeSessionQuery.isError ? <>{newUserTab ? tr('创建独立对话失败，请重试。') : tr('恢复对话失败，请重试。')}<button onClick={() => { void activeSessionQuery.refetch() }}>{newUserTab ? tr('重试创建对话') : tr('重试恢复对话')}</button></> : newUserTab ? tr('正在为此用户创建独立对话…') : tr('正在恢复最近的对话…')}
          </div> : <Outlet context={{ isMember, user, userAvatarUrl: user ? getUserAvatarUrl(user, avatarRevision) : undefined, sessionId, sessionReady, sessionReadable, persistedRunStatus, runStatusChecking, clientId, chatRunning, chatStopping, setChatRunning, setChatStopping, chatRunId, chatRunSessionId, chatRunToken, setChatRunId, setChatAbortController, abortChatRun, chatRuns, beginChatRun, updateChatRunItems, queueNextTurnMessage, setNextTurnMessageStatus, removeNextTurnMessage, reorderNextTurnMessages, finishChatRun, clearChatRun, restoreChatRun, setSessionId, detachSession, notifySessionDeleted, sessions: webSessions, refreshSessions, createNewSession, overview, reasoningControl, refreshOverview } satisfies ShellOutletContext} />}
        </main></WorkspaceLayout>
      </div>

      <aside className={`drawer ${ui.drawerOpen ? 'show' : ''}`} inert={!ui.drawerOpen} role="dialog" aria-label={tr("上下文窗口")} aria-modal="true" aria-hidden={!ui.drawerOpen}>
        <div className="drawer-head"><div className="context-drawer-heading"><strong>{tr("上下文窗口")}</strong><span>{sessionId ? sessionLabel(sessionId) : tr('新会话 · 系统提示词已就绪')}</span></div><button className="icon-btn" onClick={() => ui.setDrawerOpen(false)} aria-label={tr("关闭")}><X size={17} /></button></div>
        <div className="drawer-body context-drawer-body">
          <section className="context-injection-panel" aria-label={tr('系统提示词数据注入策略')}>
            <div className="context-injection-panel-head"><strong>{tr('数据注入策略')}</strong><small>{tr('当前用户配置 · 只读')}</small></div>
            <div className="context-injection-grid">
              <article className={`context-injection-bubble ${perceptionInjection.mode}`} aria-label={`${tr('感知数据注入情况')}：${perceptionInjection.label}`}>
                <span className="context-injection-icon"><BrainCircuit size={17} /></span>
                <span><small>{tr('感知数据注入情况')}</small><strong>{perceptionInjection.label}</strong><em>{perceptionInjection.detail}</em></span>
              </article>
              <article className={`context-injection-bubble ${expandInjection.mode}`} aria-label={`${tr('拓展数据注入情况')}：${expandInjection.label}`}>
                <span className="context-injection-icon"><Shapes size={17} /></span>
                <span><small>{tr('拓展数据注入情况')}</small><strong>{expandInjection.label}</strong><em>{expandInjection.detail}</em></span>
              </article>
            </div>
          </section>
          <section className="context-drawer-card context-token-card">
            <div className="context-card-head"><span><CircleGauge size={17} /><strong>{tr('Token 占用概览')}</strong></span><small>{!contextAvailable ? tr('暂不可用') : ['estimated', 'local_estimate'].includes(contextTokens?.measurement || '') ? tr('运行时估算') : contextTokens?.measurement === 'provider_reference' ? tr('Provider 参考') : tr('当前输入窗口')}</small></div>
            <div className="context-metric-grid two-columns">
              <div className="context-metric"><span>{tr("系统提示词")}</span><strong>{contextAvailable ? formatTokens(contextTokens?.system_prompt_tokens ?? 0) : '—'}</strong><small>Token</small></div>
              <div className="context-metric"><span>{tr("工具定义")}</span><strong>{contextAvailable ? formatTokens(contextTokens?.tool_schema_tokens ?? 0) : '—'}</strong><small>Token</small></div>
              <div className="context-metric"><span>{tr('对话与摘要')}</span><strong>{contextAvailable ? formatTokens(Number(contextTokens?.conversation_tokens ?? contextWindow?.tokens.context_tokens ?? 0) + Number(contextTokens?.summary_tokens ?? 0)) : '—'}</strong><small>Token</small></div>
              <div className="context-metric emphasized"><span>{tr('当前总占用')}</span><strong>{contextAvailable ? formatTokens(contextTokens?.total_tokens ?? 0) : '—'}</strong><small>Token</small></div>
              <div className="context-metric"><span>{tr('容量上限')}</span><strong>{contextLimit ? formatTokens(contextLimit) : '—'}</strong><small>{tr('配置窗口 · Token')}</small></div>
              <div className="context-metric"><span>{tr('有效输入上限')}</span><strong>{contextTokens?.input_limit_tokens ? formatTokens(contextTokens.input_limit_tokens) : '—'}</strong><small>{contextTokens?.input_limit_source === 'max_input_tokens' ? tr('模型输入上限 · Token') : contextTokens?.input_limit_source === 'context_window' ? tr('模型窗口 · Token') : tr('配置兜底 · Token')}</small></div>
              <div className="context-metric"><span>{tr('压缩阈值')}</span><strong>{runtimeThreshold == null ? '—' : formatTokens(runtimeThreshold)}</strong><small>{runtimeThreshold === null ? tr('软压缩暂缓') : 'Token'}</small></div>
              <div className="context-metric"><span>{tr('Token 总命中率')}</span><strong>{sessionId && overview?.session_id === sessionId ? cacheHitRate : '—'}</strong><small>{tr('当前对话空间累计')}</small></div>
            </div>
            <div className="context-capacity"><div><span>{tr('上下文容量')}</span><strong>{contextAvailable ? `${Number(contextTokens?.percent ?? 0).toFixed(2)}%` : '—'}</strong></div><span className="context-capacity-track"><i style={{ width: `${contextAvailable ? contextTokens?.percent ?? 0 : 0}%` }} /></span></div>
          </section>

          <section className="context-drawer-card">
            <div className="context-card-head"><span><MessageSquarePlus size={17} /><strong>{tr('对话统计')}</strong></span><small>{tr('上下文与完整历史')}</small></div>
            <div className="context-metric-grid three-columns">
              <div className="context-metric"><span>{tr('有效上下文')}</span><strong>{contextWindow?.conversation.cards_active ?? '—'}</strong><small>{tr('卡片')}</small></div>
              <div className="context-metric"><span>{tr('完整历史')}</span><strong>{contextWindow?.conversation.last_seq ?? '—'}</strong><small>{tr('卡片')}</small></div>
              <div className="context-metric"><span>{tr('整合次数')}</span><strong>{contextWindow?.conversation.integration_count ?? '—'}</strong><small>{tr('次')}</small></div>
              <div className="context-metric"><span>{tr('工具调用')}</span><strong>{contextWindow?.conversation.session_tool_calls ?? contextWindow?.conversation.total_tool_calls ?? '—'}</strong><small>{tr('次')}</small></div>
            </div>
          </section>

          <section className="context-drawer-card">
            <div className="context-card-head"><span><ListChecks size={17} /><strong>{tr('任务与定时')}</strong></span><small>{tr('当前调度')}</small></div>
            <div className="context-metric-grid two-columns">
              <div className="context-metric"><span>{tr('活跃任务计划')}</span><strong>{contextWindow?.tasks.active_plans ?? '—'}</strong><small>{tr('项')}</small></div>
              <div className="context-metric"><span>{tr('等待定时任务')}</span><strong>{contextWindow?.tasks.waiting_crons ?? '—'}</strong><small>{tr('项')}</small></div>
            </div>
          </section>

          <section className="context-drawer-card">
            <div className="context-card-head"><span><Wrench size={17} /><strong>{tr('工具与子智能体')}</strong></span><small>{tr('能力启用状态')}</small></div>
            <div className="context-metric-grid three-columns">
              <div className="context-metric"><span>{tr('启用工具')}</span><strong>{contextWindow?.capabilities.tools_enabled ?? '—'}</strong><small>{tr('个')}</small></div>
              <div className="context-metric"><span>{tr('禁用工具')}</span><strong>{contextWindow?.capabilities.tools_disabled ?? '—'}</strong><small>{tr('个')}</small></div>
              <div className="context-metric"><span>{tr("子智能体")}</span><strong>{contextWindow?.capabilities.agents_enabled ?? '—'}</strong><small>{tr('个')}</small></div>
            </div>
          </section>

          <section className="context-drawer-card">
            <div className="context-card-head"><span><BookOpen size={17} /><strong>{tr('知识库状态')}</strong></span><small>{tr('当前注入范围')}</small></div>
            <div className="context-metric-grid two-columns">
              <div className="context-metric"><span>{tr('启用知识')}</span><strong>{contextWindow?.knowledge.enabled ?? '—'}</strong><small>{tr('项')}</small></div>
              <div className="context-metric"><span>{tr('禁用知识')}</span><strong>{contextWindow?.knowledge.disabled ?? '—'}</strong><small>{tr('项')}</small></div>
            </div>
          </section>

          <section className="context-drawer-card compact-card">
            <div className="context-card-head"><span><RadioTower size={17} /><strong>{tr("外部消息")}</strong></span><small>{tr('连接状态')}</small></div>
            <div className="context-single-stat"><span>{tr('已连接的外部消息模块')}</span><strong>{contextWindow?.messages.connected ?? '—'}<small> {tr('个')}</small></strong></div>
          </section>

          <section className="context-drawer-card compact-card">
            <div className="context-card-head"><span><Shapes size={17} /><strong>{tr('拓展与感知')}</strong></span><small>{tr('模块接入数量')}</small></div>
            <div className="context-metric-grid two-columns">
              <div className="context-metric"><span>{tr('已接入拓展')}</span><strong>{contextWindow?.integrations.expands ?? '—'}</strong><small>{tr('个')}</small></div>
              <div className="context-metric"><span>{tr('已接入感知')}</span><strong>{contextWindow?.integrations.senses ?? '—'}</strong><small>{tr('个')}</small></div>
            </div>
          </section>
        </div>
      </aside>
      {ui.drawerOpen && <button className="drawer-backdrop" aria-label={tr('关闭运行状态')} onClick={() => ui.setDrawerOpen(false)} />}

      <HistorySearchDrawer
        user={user}
        open={historyDrawerOpen}
        sessions={historySessionsData?.sessions ?? []}
        activeSessionId={sessionId}
        loading={!historySessionsData && (historyQuery.isLoading || historyQuery.isFetching)}
        loadingMore={historyLoadingMore}
        hasMore={Boolean(historySessionsData?.has_more)}
        error={historyQuery.isError}
        chatRunning={chatRunning}
        switchingSessionId={historySwitchingSessionId}
        actionError={historySwitchError}
        selectedDate={historyArchiveDate}
        onClose={() => setHistoryDrawerOpen(false)}
        onDateChange={setHistoryArchiveDate}
        favoritesOnly={historyBrowser.favoritesOnly}
        favoritesCount={historySessionsData?.favorites_count ?? sessionsQuery.data?.favorites_count}
        onFavoritesChange={historyBrowser.setFavoritesOnly}
        tag={historyBrowser.tag}
        onTagChange={historyBrowser.setTag}
        onSearchChange={historyBrowser.setSearch}
        onMarkSession={markHistorySession}
        onRenameSession={renameHistorySession}
        onSelectSession={(targetSessionId) => { void selectHistorySession(targetSessionId) }}
        onDeleteSession={deleteHistorySession}
        onDeleteAllSessions={deleteAllHistorySessions}
        onRetrySummary={retryHistorySummary}
        onLoadMore={() => { void historyBrowser.loadMore().catch((error: unknown) => setHistorySwitchError(error instanceof Error ? error.message : '加载历史对话失败')) }}
      />

      {commandOpen && <div className="command-layer show" onMouseDown={(event) => { if (event.target === event.currentTarget) setCommandOpen(false) }}>
        <div className="command-box" role="dialog" aria-label={tr('全局搜索与命令')} aria-modal="true">
          <div className="command-search-row">
            {commandMode === 'slash'
              ? <button type="button" className="command-back" onClick={() => { setCommandMode('main'); setCommandQuery('') }} aria-label={tr('返回快捷指令')}><ArrowLeft size={18} /></button>
              : <KemoIcon name="search" size={19} /> }
            <input
              ref={commandInputRef}
              className="command-input"
              value={commandQuery}
              onChange={(event) => setCommandQuery(event.target.value)}
              placeholder={commandMode === 'slash' ? tr('搜索斜杠指令…') : tr('搜索对话操作、指令或页面…')}
              aria-label={commandMode === 'slash' ? tr('搜索斜杠指令') : tr('搜索快捷指令')}
            />
          </div>
          {commandMode === 'slash' ? <div className="command-list command-slash-list">
            <div className="command-reference-head"><span className="command-reference-icon"><Slash size={20} /></span><span><strong>{tr('斜杠指令参考')}</strong><small>{tr('CLI 与外部消息链路使用的“/”指令')}</small></span></div>
            <div className="command-card-grid command-reference-grid">
              {filteredSlashCommands.map((item) => <article className="command-slash-card" key={item.command}><code>{item.command}</code><span>{item.description}</span></article>)}
            </div>
            {!filteredSlashCommands.length && <div className="command-empty">{tr('没有匹配的斜杠指令')}</div>}
          </div> : <div className="command-list">
            {filteredConversationCommands.length > 0 && <section className="command-section" aria-labelledby="conversation-command-title">
              <h3 id="conversation-command-title">{tr("对话操作")}</h3>
              <div className="command-card-grid">{filteredConversationCommands.map((command) => {
                return <button className={`command-item ${command.tone || ''}`} type="button" key={command.id}
                  disabled={chatRunning || location.pathname !== '/chat' || Boolean(sessionId && !sessionReady && command.id !== 'new')}
                  onClick={() => runCommand(command.action)}><span className="command-item-icon"><KemoIcon name={command.icon} size={18} /></span><span><strong>{tr(command.label)}</strong><small>{location.pathname !== '/chat' ? tr('请先进入对话页面') : tr(command.detail)}</small></span></button>
              })}</div>
            </section>}
            {showSlashCommand && <section className="command-section" aria-labelledby="slash-command-title">
              <h3 id="slash-command-title">{tr('查看指令')}</h3>
              <div className="command-card-grid"><button className="command-item command-reference-entry" type="button" onClick={() => { setCommandMode('slash'); setCommandQuery(''); requestAnimationFrame(() => commandInputRef.current?.focus()) }}><span className="command-item-icon"><Slash size={18} /></span><span><strong>{tr('查看斜杠指令')}</strong><small>{tr('浏览 CLI 与外部消息链路使用的“/”指令')}</small></span></button></div>
            </section>}
            {filteredNavigationCommands.length > 0 && <section className="command-section" aria-labelledby="navigation-command-title">
              <h3 id="navigation-command-title">{tr('侧边栏功能')}</h3>
              <div className="command-card-grid">{filteredNavigationCommands.map((command) => {
                return <button className="command-item" type="button" key={command.id} onClick={() => runCommand(command.action)}><span className="command-item-icon"><KemoIcon name={command.id} size={18} /></span><span><strong>{command.label}</strong><small>{command.detail}</small></span></button>
              })}</div>
            </section>}
            {!filteredConversationCommands.length && !showSlashCommand && !filteredNavigationCommands.length && <div className="command-empty">{tr('没有匹配的快捷指令')}</div>}
          </div>}
        </div>
      </div>}
    </div>
  )
}
