import { useInfiniteQuery } from '@tanstack/react-query'
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { getHistory } from '../api/client'
import { t } from '../i18n'
import { useTransitionPresence } from '../hooks/useTransitionPresence'
import { buildHistoryItems, mergeHistoryPages } from './chatHistory'
import { groupAssistantOutput, type OutputItem } from './assistantOutput'

type Cursor = { before?: number; after?: number }
type Props = {
  user: string; sessionId: string; integrationId: string; lastSeq: number
  renderItem: (entry: OutputItem) => ReactNode
}

export function HistoryProcess({ id, open, ...props }: Props & { id: string; open?: boolean }) {
  // Interrupted or unfinished turns have no final-answer avatar toggle.
  const [localOpen, setLocalOpen] = useState(false)
  const visible = open ?? localOpen
  const panel = useRef<HTMLDivElement>(null)
  const present = useTransitionPresence(visible, panel, 'height')
  return <>
    {open === undefined && <button className="process-page" type="button" aria-expanded={visible}
      aria-controls={id} onClick={() => setLocalOpen(value => !value)}>
      {visible ? t('折叠处理过程') : t('展开处理过程')}
    </button>}
    <div ref={panel} id={id} className="assistant-processing" data-foldable="true" inert={!visible} hidden={!visible}>
      {present && <ProcessWindow {...props} />}
    </div>
  </>
}

// This window belongs to one reply. Never use the outer conversation cursor.
function ProcessWindow({ user, sessionId, integrationId, lastSeq, renderItem }: Props) {
  const host = useRef<HTMLDivElement>(null)
  const restore = useRef<{ node: HTMLElement; top: number } | null>(null)
  const query = useInfiniteQuery({
    queryKey: ['history-process', user, sessionId, integrationId, lastSeq],
    initialPageParam: {} as Cursor,
    queryFn: ({ pageParam, signal }) => getHistory(user, sessionId, {
      view: 'process', integrationId, limit: 40, ...pageParam,
    }, signal),
    getNextPageParam: (page): Cursor | undefined => page.pagination?.has_more_after ? { after: page.pagination.last_seq } : undefined,
    getPreviousPageParam: (page): Cursor | undefined => page.pagination?.has_more_before ? { before: page.pagination.first_seq } : undefined,
    maxPages: 3, staleTime: Infinity, gcTime: 0, retry: false,
  })
  const entries = useMemo(() => {
    const history = mergeHistoryPages(query.data?.pages.slice().reverse())
    return groupAssistantOutput(buildHistoryItems(history)).flatMap(section =>
      section.kind === 'process' ? section.items : [section.entry])
  }, [query.data])
  const { fetchPreviousPage, fetchNextPage, hasPreviousPage, hasNextPage, isFetching } = query
  const load = useCallback((older: boolean) => {
    if (isFetching || !(older ? hasPreviousPage : hasNextPage)) return
    const scroll = host.current?.closest<HTMLElement>('.chat-scroll')
    if (scroll && host.current) {
      const top = scroll.getBoundingClientRect().top
      const nodes = Array.from(host.current.querySelectorAll<HTMLElement>('[data-output-id]'))
      const node = nodes.find(el => el.getBoundingClientRect().bottom > top) ?? nodes.at(-1)
      if (node) restore.current = { node, top: node.getBoundingClientRect().top }
    }
    void (older ? fetchPreviousPage() : fetchNextPage())
  }, [isFetching, hasPreviousPage, hasNextPage, fetchPreviousPage, fetchNextPage])
  useLayoutEffect(() => {
    const saved = restore.current
    if (query.isFetching || !saved) return
    restore.current = null
    const scroll = saved.node.closest<HTMLElement>('.chat-scroll')
    if (scroll && saved.node.isConnected) scroll.scrollTop += saved.node.getBoundingClientRect().top - saved.top
  }, [query.isFetching, query.data])
  useEffect(() => {
    const el = host.current
    const scroll = el?.closest<HTMLElement>('.chat-scroll')
    if (!scroll || !el || query.isError) return
    let last = scroll.scrollTop
    const read = () => {
      if (isFetching) {
        const saved = restore.current
        if (saved) saved.top = saved.node.getBoundingClientRect().top
        return
      }
      const next = scroll.scrollTop
      const box = el.getBoundingClientRect()
      const frame = scroll.getBoundingClientRect()
      if (next > last && box.bottom >= frame.top && box.bottom <= frame.bottom + 360) load(false)
      if (next < last && box.top <= frame.bottom && box.top >= frame.top - 360) load(true)
      last = next
    }
    scroll.addEventListener('scroll', read, { passive: true })
    return () => scroll.removeEventListener('scroll', read)
  }, [load, isFetching, query.isError])
  const edge = (older: boolean) => {
    if (!(older ? query.hasPreviousPage : query.hasNextPage)) return null
    const error = older ? query.isFetchPreviousPageError : query.isFetchNextPageError
    const busy = older ? query.isFetchingPreviousPage : query.isFetchingNextPage
    return <button className="process-page" type="button" disabled={query.isFetching} onClick={() => load(older)}>
      {busy ? t('正在加载…') : error ? t('重试') : older ? t('上一页') : t('加载更多')}
    </button>
  }
  return <div ref={host} className="history-process" aria-busy={query.isFetching}>
    {query.isPending && <span role="status">{t('正在加载…')}</span>}
    {query.isError && !query.data && <button className="process-page" onClick={() => void query.refetch()}>
      {t('读取失败')} · {t('重试')}
    </button>}
    {edge(true)}
    <div className="assistant-processing" data-foldable="true">{entries.map(renderItem)}</div>
    {edge(false)}
  </div>
}
