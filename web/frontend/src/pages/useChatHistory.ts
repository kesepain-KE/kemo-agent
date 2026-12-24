import { useCallback, useEffect, useLayoutEffect, useMemo, useState } from 'react'
import { useInfiniteQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { getHistory } from '../api/client'
import { HISTORY_PAGE_SIZE } from './chatRunSupport'
import { chatHistoryKey, historyHeadOptions } from './chatHistory'

import type { HistoryResponse } from '../types/api'

const WINDOW_SIZE = 40
const MAX_PAGES = 3
export type HistoryDirection = 'older' | 'newer' | { seq: number; id: string }
type ReadingRange = { head: WeakRef<HistoryResponse>; pages: WeakRef<HistoryResponse>[] }
const readingRanges = new WeakMap<QueryClient, ReadingRange[]>()
const cachedBytes = new WeakMap<object, number>()

function historyBytes(data: unknown) {
  if (!data || typeof data !== 'object') return 0
  const previous = cachedBytes.get(data)
  if (previous !== undefined) return previous
  const bytes = JSON.stringify(data).length * 2
  cachedBytes.set(data, bytes)
  return bytes
}

export function useChatHistory(
  user: string, sessionId: string, enabled: boolean, frozenBefore?: number,
) {
  const client = useQueryClient()
  // A running recovery checkpoint is an exclusive RAW sequence, not a turn ordinal.
  const view = frozenBefore === undefined ? 'turns' : undefined
  const pageOptions = useCallback((before: number, limit = 100) => ({
    queryKey: [...chatHistoryKey(user, sessionId, frozenBefore), 'page', before, ...(limit === 100 ? [] : [limit])],
    queryFn: ({ signal }: { signal: AbortSignal }) => getHistory(
      user, sessionId, { limit, before, view: before === frozenBefore ? 'recovery' : view }, signal,
    ),
    staleTime: Infinity,
    gcTime: 120_000,
    retry: false,
  }), [user, sessionId, frozenBefore, view])
  const history = useInfiniteQuery({
    queryKey: chatHistoryKey(user, sessionId, frozenBefore),
    queryFn: ({ pageParam, signal }) => pageParam === undefined
      ? getHistory(user, sessionId, historyHeadOptions(frozenBefore), signal)
      : client.fetchQuery(pageOptions(pageParam)),
    initialPageParam: undefined as number | undefined,
    getNextPageParam: (lastPage) => lastPage.pagination?.has_more_before
      ? lastPage.pagination.next_before ?? undefined
      : undefined,
    enabled,
    retry: false,
    staleTime: 60_000,
    gcTime: 120_000,
  })
  // The live head and its full user index stay in the normal cache. Reading an
  // old range must not replace the head used for run recovery, edits or handoff.
  const head = history.data?.pages[0]
  const turns = head?.pagination?.cursor_unit === 'integration'
  const tail = (turns ? head?.pagination?.last_integration_number : head?.pagination?.last_seq) ?? 0
  const span = turns ? HISTORY_PAGE_SIZE : WINDOW_SIZE
  const windowed = turns || head?.pagination?.cursor_unit === 'raw_seq' && tail > span * MAX_PAGES
  // Match the six reading positions kept by ChatPage, without retaining evicted
  // queries. A changed head (edit, withdrawal or new turn) invalidates its range.
  const [ranges, setRanges] = useState<ReadingRange[]>(() => readingRanges.get(client) ?? [])
  useLayoutEffect(() => { readingRanges.set(client, ranges) }, [client, ranges])
  const pages = useMemo(() => {
    const saved = head && ranges.find(entry => entry.head.deref() === head)?.pages.map(page => page.deref())
    return saved && saved.every((page): page is HistoryResponse => !!page) ? saved : history.data?.pages
  }, [head, ranges, history.data?.pages])
  const start = pages?.at(-1)?.pagination
  const endPage = pages?.[0]?.pagination
  const first = (turns ? start?.first_integration_number : start?.first_seq) ?? 0
  const last = (turns ? endPage?.last_integration_number : endPage?.last_seq) ?? 0
  const hasNewer = windowed && last < tail
  const before = pages?.at(-1)?.pagination?.next_before
  const resetRange = useCallback(() => {
    if (head) setRanges(current => current.filter(entry => entry.head.deref() !== head))
  }, [head])

  const readRange = useCallback(async (
    direction: HistoryDirection, current: () => boolean,
  ) => {
    if (!head || !pages || !windowed) return false
    const jump = typeof direction === 'object'
    const end = jump ? Math.min(tail, Math.max(span, direction.seq + Math.floor(span * 0.75) - 1))
      : direction === 'older' ? first - 1 : Math.min(tail, last + span)
    const limit = direction === 'newer' ? end - last : span
    if (end < 1 || limit < 1) return false
    const options = pageOptions(end + 1, limit)
    const page = await client.fetchQuery(options)
    if (!current()) return false
    const bounds = page.pagination
    const valid = bounds && bounds.cursor_unit === head.pagination?.cursor_unit
      && (turns ? bounds.last_integration_number : bounds.last_seq) === end
      && (turns ? bounds.first_integration_number : bounds.first_seq) === Math.max(1, end - limit + 1)
    const matched = !jump || page.cards.some(card =>
      (turns ? card.message?.integration_number : card.seq) === direction.seq && `history_${card.card_id}_user` === direction.id
      && card.message?.role === 'user' && !page.integrations.some(i => i.integration_id === card.integration_id && i.withdrawn))
    if (!valid || !matched) {
      client.removeQueries({ queryKey: options.queryKey, exact: true })
      return false
    }
    const next = jump ? [page] : direction === 'older'
      ? [...pages, page].slice(-MAX_PAGES) : [page, ...pages].slice(0, MAX_PAGES)
    setRanges(current => [
      { head: new WeakRef(head), pages: next.map(value => new WeakRef(value)) },
      ...current.filter(entry => entry.head.deref() !== head).slice(0, 5),
    ])
    return true
  }, [head, pages, windowed, tail, first, last, client, pageOptions, span, turns])

  useEffect(() => {
    if (!enabled || !before || history.isFetching) return
    // Warm one adjacent page, never the entire path to a jump target.
    const timer = window.setTimeout(() => {
      void client.prefetchQuery(pageOptions(before, windowed ? span : 100))
    }, 150)
    return () => window.clearTimeout(timer)
  }, [client, pageOptions, enabled, before, windowed, history.isFetching, history.dataUpdatedAt, span])

  useEffect(() => {
    // Retain recent pages across switches, bounded by both bytes and sessions.
    const cached = client.getQueryCache().findAll({ queryKey: ['history'] })
      .filter(query => !query.isActive() && query.state.fetchStatus === 'idle')
      .sort((a, b) => b.state.dataUpdatedAt - a.state.dataUpdatedAt)
    let bytes = 0
    const sessions = new Set<string>()
    for (const query of cached) {
      const scope = JSON.stringify(query.queryKey.slice(0, 3))
      sessions.add(scope)
      bytes += historyBytes(query.state.data)
      if (sessions.size > 6 || bytes > 32 * 1024 * 1024) {
        client.removeQueries({ queryKey: query.queryKey, exact: true })
      }
    }
  }, [client, user, sessionId, history.dataUpdatedAt, pages])

  return { ...history, pages, windowed, hasNewer, readRange, resetRange,
    hasNextPage: windowed ? first > 1 : history.hasNextPage }
}
