import type { OverviewResponse, ChatItem, GuidanceMode, SessionsResponse } from '../types/api'
import type { DraftPackageReference, PendingUploadedFile } from '../store/chatDrafts'
import type { ReasoningEffort, ReasoningEffortOption } from '../reasoningEffort'
import type { PersistedExecution, PersistedRunStatus } from '../api/streamClient'

export interface ProviderReasoningControl {
  value: ReasoningEffort
  options: readonly ReasoningEffortOption[]
  disabled: boolean
  emptyLabel: string
  notice?: string
  error?: string
  onChange: (value: ReasoningEffort) => void
}

export interface ShellOutletContext {
  firstVisit?: boolean
  followLatest?: boolean
  setFollowLatest?: (enabled: boolean) => void
  isMember?: boolean
  user: string
  userAvatarUrl?: string
  sessionId: string
  sessionReady?: boolean
  sessionReadable?: boolean
  persistedRunStatus?: PersistedRunStatus
  persistedExecution?: PersistedExecution
  refreshChatRun: () => void
  runStatusChecking: boolean
  clientId: string
  chatRunning: boolean
  chatStopping: boolean
  setChatRunning: (running: boolean, user?: string, sessionId?: string, runId?: string) => void
  setChatStopping: (stopping: boolean, user?: string, sessionId?: string, runId?: string, logicalRunId?: string) => void
  chatRunId: string
  chatRunSessionId: string
  chatRunToken: string
  setChatRunId: (runId: string, user?: string, sessionId?: string, expectedRunId?: string) => void
  setChatAbortController: (controller: AbortController | null, user?: string, sessionId?: string, runId?: string) => void
  abortChatRun: (user?: string, sessionId?: string, runId?: string, logicalRunId?: string) => void
  chatRuns: Record<string, ChatRunSnapshot>
  beginChatRun: (user: string, sessionId: string, runId: string, historyUserMessages: number) => void
  updateChatRunItems: (user: string, sessionId: string, updater: ChatItemsUpdater) => void
  queueNextTurnMessage: (user: string, sessionId: string, message: PendingNextTurnMessage) => void
  setNextTurnMessageStatus: (user: string, sessionId: string, messageId: string, status: PendingNextTurnMessage['status'], error?: string) => void
  removeNextTurnMessage: (user: string, sessionId: string, messageId: string) => void
  reorderNextTurnMessages: (user: string, sessionId: string, messageId: string, targetId: string) => void
  finishChatRun: (user: string, sessionId: string, committed: boolean, expectedRunId?: string) => void
  clearChatRun: (user: string, sessionId: string) => void
  restoreChatRun: (user: string, sessionId: string, value: ChatRunSnapshot) => void
  setSessionId: (sessionId: string) => void
  detachSession: () => void
  notifySessionDeleted: (sessionId: string) => void
  sessions: SessionsResponse['sessions']
  refreshSessions: () => Promise<SessionsResponse | undefined>
  createNewSession: () => Promise<string | undefined>
  overview?: OverviewResponse
  reasoningControl: ProviderReasoningControl
  refreshOverview: () => void
}

export type ChatItemsUpdater = ChatItem[] | ((items: ChatItem[]) => ChatItem[])

export interface PendingNextTurnMessage {
  id: string
  content: string
  mode?: GuidanceMode
  uploadedFiles?: PendingUploadedFile[]
  packageReferences?: DraftPackageReference[]
  historyUserMessages: number
  status: 'queued' | 'sending' | 'guiding' | 'error'
  error?: string
}

export interface ChatRunSnapshot {
  items: ChatItem[]
  phase: 'streaming' | 'awaiting_history' | 'idle'
  runId: string
  historyUserMessages: number
  nextTurnQueue: PendingNextTurnMessage[]
  recovered?: boolean
  snapshotRevision?: number
  historyBefore?: number
  connectionNotice?: string
  historyUpdatedAfter?: number
}
