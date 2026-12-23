import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient, type UseQueryResult } from '@tanstack/react-query'
import { getSessions } from '../api/client'
import { isHistoryTagNotFound, type ArchiveTag } from '../api/historyTags'
import type { SessionsResponse } from '../types/api'

/** Filters belong to server pagination; drafts remain inside the search input. */
export function useHistoryBrowser(user: string, open: boolean, recent: UseQueryResult<SessionsResponse, Error>) {
  const client = useQueryClient()
  const [archiveDate, setArchiveDate] = useState('')
  const [recentFirst, setRecentFirst] = useState(false)
  const [favoritesOnly, setFavoritesOnly] = useState(false)
  const [search, setSearch] = useState('')
  const [selection, setSelection] = useState<{ user: string; tag: ArchiveTag } | null>(null)
  const [loadingMore, setLoadingMore] = useState(false)
  const selected = open && selection?.user === user ? selection.tag : null
  const tagId = selected?.id
  const filterKey = ['history-sessions', user, archiveDate, favoritesOnly, search, tagId, recentFirst]
  const filtered = Boolean(recentFirst || archiveDate || favoritesOnly || search || tagId)
  const queryKey = filtered ? filterKey : ['sessions', user]
  const requestPage = (before = '', signal?: AbortSignal) =>
    getSessions(user, search, 50, before, 'all', archiveDate, favoritesOnly, signal, tagId, { recentFirst })
  const identity = JSON.stringify([user, open, ...queryKey])
  const currentIdentity = useRef(identity)
  const generation = useRef(0)
  if (currentIdentity.current !== identity) {
    currentIdentity.current = identity
    generation.current += 1
  }
  const pendingPage = useRef<number | null>(null)
  const filteredQuery = useQuery({
    queryKey: filterKey,
    queryFn: ({ signal }) => requestPage('', signal),
    enabled: Boolean(user && open && filtered),
    retry: (failures, error) => !isHistoryTagNotFound(error) && failures < 3,
  })
  const query = filtered ? filteredQuery : recent
  const data = query.data
  useEffect(() => {
    setLoadingMore(false)
  }, [identity])
  useEffect(() => {
    if (!open) { setArchiveDate(''); setRecentFirst(false); setFavoritesOnly(false); setSearch(''); setSelection(null) }
  }, [open])
  useEffect(() => { setSelection(null) }, [user])
  useEffect(() => {
    if (tagId && isHistoryTagNotFound(filteredQuery.error)) setSelection(null)
  }, [tagId, filteredQuery.error])

  const loadMore = async () => {
    const requestedGeneration = generation.current
    if (!user || !data?.has_more || !data.next_cursor || pendingPage.current === requestedGeneration) return
    pendingPage.current = requestedGeneration
    setLoadingMore(true)
    try {
      const page = await requestPage(data.next_cursor)
      // A late page must never repopulate a different user/filter, or undo a refetch.
      if (generation.current !== requestedGeneration) return
      client.setQueryData<SessionsResponse>(queryKey, current => {
        if (!current || current !== data) return current
        const keys = new Set(current.sessions.map(item => `${item.source || 'web'}:${item.session_id}`))
        return { ...page, sessions: [...current.sessions, ...page.sessions.filter(item => !keys.has(`${item.source || 'web'}:${item.session_id}`))] }
      })
    } catch (error) {
      if (generation.current !== requestedGeneration) return
      if (tagId && isHistoryTagNotFound(error)) setSelection(null)
      else throw error
    } finally {
      if (pendingPage.current === requestedGeneration) pendingPage.current = null
      if (generation.current === requestedGeneration) setLoadingMore(false)
    }
  }
  const tag = selected && data?.tag_id === selected.id && data.tag_name
    ? { id: selected.id, name: data.tag_name }
    : selected
  return {
    archiveDate, setArchiveDate, recentFirst, setRecentFirst, favoritesOnly, setFavoritesOnly, tag,
    setTag: (next: ArchiveTag | null) => setSelection(next ? { user, tag: next } : null),
    search, setSearch, query, loadingMore, loadMore,
  }
}
