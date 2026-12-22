import { useEffect, useState } from 'react'
import { useInfiniteQuery } from '@tanstack/react-query'
import { SEARCH_MIN_OPTIONS } from '../components/SpringMenu'
import { listHistoryTags } from '../api/historyTags'

export function useHistoryTags(user: string, enabled = true) {
  const [search, setSearch] = useState('')
  const [query, setQuery] = useState('')
  const text = search.trim()
  useEffect(() => {
    if (!enabled) { setSearch(''); setQuery(''); return }
    if (!text) { setQuery(''); return }
    const timer = window.setTimeout(() => setQuery(text), 160)
    return () => window.clearTimeout(timer)
  }, [text, enabled])
  const tags = useInfiniteQuery({
    queryKey: ['history-tags', user, query],
    queryFn: ({ pageParam, signal }) => listHistoryTags(user, query, pageParam, signal),
    initialPageParam: 0,
    getNextPageParam: last => last.next_offset ?? undefined,
    enabled: Boolean(user && enabled),
    retry: false,
  })
  const items = [...new Map(tags.data?.pages.flatMap(page => page.tags.map(item => [item.id, item] as const))).values()]
  // 输入中即时筛选当前页，分页和全量检索仍由服务端负责。
  const rows = text === query ? items : items.filter(item => item.name.toLocaleLowerCase().includes(text.toLocaleLowerCase()))
  const searchable = Boolean(query || text) || (tags.data?.pages[0]?.total ?? 0) >= SEARCH_MIN_OPTIONS
  return { tags, rows, searchable, search, setSearch, query, pending: text !== query }
}
