import type { QueryClient } from '@tanstack/react-query'
import { getHistory } from '../api/client'
import { refreshSessionSummary } from '../api/sessionSummary'
import type { RunSnapshot } from '../api/streamClient'
import type { ChatItem, OverviewResponse, RunEvent } from '../types/api'
import type { ShellOutletContext } from '../components/appShellTypes'
import { chatHistoryKey, historyHeadOptions } from './chatHistory'
import { isProvisionalRunError, reduceRunEvent, resetCurrentRoundItemsForRetry, resetProviderResponseForRetry } from './chatState'

export function updateContextWindow(client: QueryClient, user: string, sessionId: string, event: RunEvent) {
  const value = event.metadata?.context_snapshot
  if (!value || typeof value !== 'object' || Array.isArray(value)) return
  const snapshot = value as OverviewResponse['context_snapshot']
  const queryKey = ['overview', user, sessionId]
  void client.cancelQueries({ queryKey, exact: true }, { revert: false })
  const updated = client.setQueryData<OverviewResponse>(queryKey, current => current ? {
    ...current,
    context_snapshot: snapshot,
    context_window: {
      ...current.context_window,
      tokens: {
        ...current.context_window.tokens,
        ...snapshot,
        context_tokens: snapshot.total_tokens - snapshot.system_prompt_tokens,
      },
      conversation: {
        ...current.context_window.conversation,
        cards_active: snapshot.cards_active,
        ...(snapshot.last_seq === undefined ? {} : { last_seq: snapshot.last_seq }),
      },
    },
  } : current)
  if (!updated) void client.invalidateQueries({ queryKey, exact: true })
}

export function reduceRecoveredRunEvent(current: ChatItem[], event: RunEvent): ChatItem[] {
  if (isProvisionalRunError(event)) return current
  if (event.type === 'retrying') {
    const failed = Math.max(1, Number(event.metadata?.failed_attempt || 1))
    const next = Math.max(failed + 1, Number(event.metadata?.next_attempt || failed + 1))
    return event.metadata?.phase === 'provider'
      ? resetProviderResponseForRetry(current, event)
      : resetCurrentRoundItemsForRetry(current, failed, next, Math.max(1, Number(event.metadata?.run_attempt || next)))
  }
  return reduceRunEvent(current, event)
}

export async function restoreRunSnapshot(
  client: QueryClient,
  snapshot: RunSnapshot,
  restore: ShellOutletContext['restoreChatRun'],
  signal?: AbortSignal,
) {
  const before = snapshot.finished || snapshot.history_seq === 0
    ? undefined
    : snapshot.history_seq + 1
  const history = await getHistory(snapshot.user, snapshot.session_id, historyHeadOptions(before), signal)
  signal?.throwIfAborted()
  client.setQueryData(chatHistoryKey(snapshot.user, snapshot.session_id, before), {
    pages: [history], pageParams: [undefined],
  })
  if (!snapshot.finished && snapshot.events.some(event =>
    event.type === 'context_compression' && event.metadata?.status === 'ready')) {
    refreshSessionSummary(client, snapshot.user, snapshot.session_id)
  }
  const windowEvent = !snapshot.finished && [...snapshot.events].reverse().find(event => event.type === 'context_window')
  if (windowEvent) updateContextWindow(client, snapshot.user, snapshot.session_id, windowEvent as RunEvent)
  const items = snapshot.finished ? [] : snapshot.events.reduce<ChatItem[]>(
    (current, event) => reduceRecoveredRunEvent(current, event as RunEvent), [],
  )
  restore(snapshot.user, snapshot.session_id, {
    runId: snapshot.run_id, items, phase: 'streaming', nextTurnQueue: [],
    historyUserMessages: Math.max(0, (history.pagination?.integration_count || 0) - 1),
    recovered: true, ...(before === undefined ? {} : { historyBefore: before }),
    connectionNotice: snapshot.snapshot_incomplete
      ? '部分实时内容超过恢复缓冲，完整结果将在本轮保存后显示。' : '',
  })
}
