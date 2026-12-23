import { act, renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ReactNode } from 'react'
import * as api from '../api/client'
import { useHistoryBrowser } from './useHistoryBrowser'
import type { SessionsResponse } from '../types/api'

const page: SessionsResponse = { user: 'alice', source: 'all', sessions: [], has_more: false, favorites_count: 78 }
afterEach(() => vi.restoreAllMocks())
function setup() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  client.setQueryData(['sessions', 'alice'], page)
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  return { client, ...renderHook(({ user, open }) => {
    const recent = useQuery({ queryKey: ['sessions', user], queryFn: () => Promise.resolve(page) })
    return useHistoryBrowser(user, open, recent)
  }, { wrapper, initialProps: { user: 'alice', open: true } }) }
}

describe('server-backed history filters', () => {
  it('combines tag, date, favorites and search; clearing tag preserves the other filters', async () => {
    const get = vi.spyOn(api, 'getSessions').mockResolvedValue(page)
    const hook = setup()
    act(() => hook.result.current.setArchiveDate('2026-10-20'))
    await waitFor(() => expect(get).toHaveBeenCalledWith('alice', '', 50, '', 'all', '2026-10-20', false, expect.any(AbortSignal), undefined, { recentFirst: false }))
    act(() => hook.result.current.setFavoritesOnly(true))
    await waitFor(() => expect(get).toHaveBeenCalledWith('alice', '', 50, '', 'all', '2026-10-20', true, expect.any(AbortSignal), undefined, { recentFirst: false }))
    act(() => { hook.result.current.setRecentFirst(true); hook.result.current.setTag({ id: 3, name: '开发' }); hook.result.current.setSearch('正文搜索') })
    await waitFor(() => expect(get).toHaveBeenCalledWith('alice', '正文搜索', 50, '', 'all', '2026-10-20', true, expect.any(AbortSignal), 3, { recentFirst: true }))
    act(() => hook.result.current.setTag(null))
    await waitFor(() => expect(get).toHaveBeenCalledWith('alice', '正文搜索', 50, '', 'all', '2026-10-20', true, expect.any(AbortSignal), undefined, { recentFirst: true }))
    hook.rerender({ user: 'alice', open: false })
    await waitFor(() => expect(hook.result.current.favoritesOnly).toBe(false))
    expect(hook.result.current.recentFirst).toBe(false)
    expect(hook.result.current.archiveDate).toBe('')
    expect(hook.result.current.search).toBe('')
  })

  it('uses the same tag for pagination and discards pages from a superseded tag', async () => {
    const first = { ...page, tag_id: 12, tag_name: '项目', has_more: true, next_cursor: 'cursor' }
    let resolvePage!: (value: SessionsResponse) => void
    const get = vi.spyOn(api, 'getSessions').mockImplementation((_user, _query, _limit, before, _source, _date, _fav, _signal, tag) =>
      before ? new Promise(resolve => { resolvePage = resolve }) : Promise.resolve(tag === 12 ? first : page))
    const hook = setup()
    act(() => { hook.result.current.setRecentFirst(true); hook.result.current.setTag({ id: 12, name: '旧名称' }) })
    await waitFor(() => expect(hook.result.current.tag?.name).toBe('项目'))
    let pending!: Promise<void>
    act(() => { pending = hook.result.current.loadMore() })
    expect(get).toHaveBeenCalledWith('alice', '', 50, 'cursor', 'all', '', false, undefined, 12, { recentFirst: true })
    act(() => hook.result.current.setTag({ id: 13, name: '新的筛选' }))
    await act(async () => {
      resolvePage({ ...page, sessions: [{ session_id: 'stale', title: '', updated_at: '' }] })
      await pending
    })
    expect(hook.result.current.tag?.id).toBe(13)
    await waitFor(() => expect(hook.result.current.query.data?.sessions).toEqual([]))
  })

  it('clears only a missing tag; same numeric id is not inherited when switching users', async () => {
    const get = vi.spyOn(api, 'getSessions').mockImplementation((_user, _query, _limit, _before, _source, _date, _fav, _signal, tag) =>
      tag === 12 ? Promise.reject(new api.ApiError('标签已删除', 404, 'history_tag_not_found')) : Promise.resolve(page))
    const hook = setup()
    act(() => { hook.result.current.setTag({ id: 12, name: '已删标签' }); hook.result.current.setFavoritesOnly(true) })
    await waitFor(() => expect(hook.result.current.tag).toBeNull())
    expect(hook.result.current.favoritesOnly).toBe(true)
    act(() => hook.result.current.setTag({ id: 13, name: '另一个标签' }))
    hook.rerender({ user: 'bob', open: true })
    expect(hook.result.current.tag).toBeNull()
    expect(get.mock.calls.filter(call => call[0] === 'bob').every(call => call[8] === undefined)).toBe(true)
  })

  it('late pagination cannot overwrite a new filter or a refreshed first page', async () => {
    const first = { ...page, has_more: true, next_cursor: 'old-cursor' }
    let resolvePage!: (value: SessionsResponse) => void
    vi.spyOn(api, 'getSessions').mockImplementation((_u, _q, _l, before) => before
      ? new Promise(resolve => { resolvePage = resolve })
      : Promise.resolve(page))
    const hook = setup()
    act(() => hook.client.setQueryData(['sessions', 'alice'], first))
    await waitFor(() => expect(hook.result.current.query.data?.has_more).toBe(true))
    let pending!: Promise<void>
    act(() => { pending = hook.result.current.loadMore() })
    act(() => hook.result.current.setFavoritesOnly(true))
    await act(async () => { resolvePage({ ...page, sessions: [{ session_id: 'stale', window: '', title: '', integration_count: 0, updated_at: '' }] }); await pending })
    await waitFor(() => expect(hook.result.current.query.data?.sessions).toEqual([]))
    expect(hook.client.getQueryData<SessionsResponse>(['sessions', 'alice'])?.next_cursor).toBe('old-cursor')
    act(() => hook.result.current.setFavoritesOnly(false))
    act(() => { pending = hook.result.current.loadMore() })
    act(() => hook.client.setQueryData(['sessions', 'alice'], { ...page, next_cursor: 'refreshed-cursor' }))
    await act(async () => { resolvePage(page); await pending })
    expect(hook.client.getQueryData<SessionsResponse>(['sessions', 'alice'])?.next_cursor).toBe('refreshed-cursor')
  })

  it('leaving and re-entering the same filter invalidates its old page request', async () => {
    let resolvePage!: (value: SessionsResponse) => void
    vi.spyOn(api, 'getSessions').mockImplementation((_u, _q, _l, before) => before
      ? new Promise(resolve => { resolvePage = resolve })
      : Promise.resolve(page))
    const hook = setup()
    act(() => hook.client.setQueryData(['sessions', 'alice'], { ...page, has_more: true, next_cursor: 'cursor' }))
    await waitFor(() => expect(hook.result.current.query.data?.has_more).toBe(true))
    let pending!: Promise<void>
    act(() => { pending = hook.result.current.loadMore() })
    act(() => hook.result.current.setFavoritesOnly(true))
    act(() => hook.result.current.setFavoritesOnly(false))
    await act(async () => {
      resolvePage({ ...page, sessions: [{ session_id: 'stale', window: '', title: '', integration_count: 0, updated_at: '' }] })
      await pending
    })
    expect(hook.result.current.query.data?.sessions).toEqual([])
    expect(hook.result.current.query.data?.next_cursor).toBe('cursor')
  })
})
