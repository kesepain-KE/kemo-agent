import { useState } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import * as api from '../api/historyTags'
import { HistorySearchDrawer } from './HistorySearchDrawer'

const archive = { user: 'alice', source: 'message:sample', session_id: 'shared', generation: 'g1', tags: [] as api.ArchiveTag[] }
const first = { id: 3, name: 'Kemo 开发', archive_count: 2 }
const second = { id: 4, name: '机械臂', archive_count: 8 }
const summary = {
  source: archive.source, session_id: archive.session_id, last_seq: 2,
  title: '外部历史', title_source: 'manual', updated_at: '2026-10-21T01:00:00+00:00',
}
const listing = (tags = [first, second], offset = 0, next: number | null = null) => ({
  user: 'alice', tags, total: tags.length, offset, next_offset: next, has_more: next !== null,
})
afterEach(() => vi.restoreAllMocks())

function setup(selected: api.ArchiveTag | null = null) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const onFavoritesChange = vi.fn()
  const onDateChange = vi.fn()
  function Fixture() {
    const [tag, setTag] = useState(selected)
    return <HistorySearchDrawer user="alice" open activeSessionId="" sessions={[summary]}
      tag={tag} onTagChange={setTag} selectedDate="2026-10-21" favoritesOnly
      onFavoritesChange={onFavoritesChange} onDateChange={onDateChange}
      onClose={vi.fn()} onSelectSession={vi.fn()} onDeleteSession={vi.fn()}
      onDeleteAllSessions={vi.fn()} onRetrySummary={vi.fn()} />
  }
  render(<QueryClientProvider client={client}><Fixture /></QueryClientProvider>)
  return { client, onFavoritesChange, onDateChange }
}

function openArchivePicker() {
  fireEvent.click(screen.getByRole('button', { name: '对话操作 外部历史' }))
  const menu = screen.getByRole('menu')
  expect(within(menu).getByRole('menuitem', { name: '重命名' })).toBeDisabled()
  expect(within(menu).getByRole('menuitem', { name: '删除' })).toBeDisabled()
  fireEvent.click(within(menu).getByRole('menuitem', { name: '标签' }))
  return within(screen.getByRole('dialog', { name: '给对话打标签' }))
}

describe('history tag picker', () => {
  it('optimistically selects several tags and keeps each desired assignment in order', async () => {
    vi.spyOn(api, 'listHistoryTags').mockResolvedValue(listing())
    const read = vi.spyOn(api, 'getSessionTags').mockResolvedValue(archive)
    let finish!: (value: typeof archive & { selected: boolean }) => void
    const assign = vi.spyOn(api, 'setSessionTagAssignment')
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
      .mockResolvedValueOnce({ ...archive, tags: [first, second], selected: true })
    setup()
    const panel = openArchivePicker()
    const arm = await panel.findByRole('button', { name: /^机械臂 / })
    await waitFor(() => expect(arm).toBeEnabled())
    expect(read).toHaveBeenCalledWith('alice', { source: archive.source, session_id: archive.session_id }, expect.any(AbortSignal))
    fireEvent.click(panel.getByRole('button', { name: /^Kemo 开发 / }))
    expect(panel.getByRole('button', { name: /^Kemo 开发 / })).toHaveAttribute('aria-pressed', 'true')
    expect(arm).toBeEnabled()
    fireEvent.click(arm)
    expect(panel.getByText('已选 2 项')).toBeInTheDocument()
    await waitFor(() => expect(assign).toHaveBeenCalledTimes(1))
    expect(assign).toHaveBeenNthCalledWith(1, 'alice', archive, 3, true)
    await act(async () => { finish({ ...archive, tags: [first], selected: true }) })
    await waitFor(() => expect(assign).toHaveBeenCalledTimes(2))
    expect(assign).toHaveBeenNthCalledWith(2, 'alice', archive, 4, true)
    await waitFor(() => expect(arm).toBeEnabled())
    expect(arm).toHaveAttribute('aria-pressed', 'true')
    expect(panel.getByText('已选 2 项')).toBeInTheDocument()
  })

  it('rolls back a failed untag, retries from authoritative state, and delays filtered-list refresh until close', async () => {
    vi.spyOn(api, 'listHistoryTags').mockResolvedValue(listing())
    const current = { ...archive, tags: [first] }
    const read = vi.spyOn(api, 'getSessionTags').mockResolvedValue(current)
    const assign = vi.spyOn(api, 'setSessionTagAssignment')
      .mockRejectedValueOnce(new Error('暂时保存失败'))
      .mockResolvedValueOnce({ ...archive, selected: false })
    const { client } = setup(first)
    const refresh = vi.spyOn(client, 'invalidateQueries')
    const panel = openArchivePicker()
    const row = await panel.findByRole('button', { name: /^Kemo 开发 / })
    await waitFor(() => expect(row).toHaveAttribute('aria-pressed', 'true'))
    fireEvent.click(row)
    expect(row).toHaveAttribute('aria-pressed', 'false')
    expect(await panel.findByRole('alert')).toHaveTextContent('暂时保存失败')
    expect(row).toHaveAttribute('aria-pressed', 'true')
    fireEvent.click(panel.getByRole('button', { name: '重试' }))
    await waitFor(() => expect(assign).toHaveBeenCalledTimes(2))
    expect(read).toHaveBeenCalledTimes(2)
    await waitFor(() => expect(row).toBeEnabled())
    expect(row).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByRole('dialog', { name: '给对话打标签' })).toBeVisible()
    expect(refresh).not.toHaveBeenCalledWith({ queryKey: ['history-sessions', 'alice'] })
    expect(panel.queryByRole('textbox', { name: '搜索标签' })).toBeNull()
    fireEvent.keyDown(row, { key: 'Escape' })
    expect(screen.queryByRole('dialog', { name: '给对话打标签' })).not.toBeInTheDocument()
    expect(refresh).toHaveBeenCalledWith({ queryKey: ['history-sessions', 'alice'] })
    expect(screen.getByRole('button', { name: '按标签筛选 · Kemo 开发' })).toHaveFocus()
  })

  it('creates and immediately assigns a tag in the archive panel', async () => {
    vi.spyOn(api, 'listHistoryTags').mockResolvedValue(listing([]))
    vi.spyOn(api, 'getSessionTags').mockResolvedValue(archive)
    const create = vi.spyOn(api, 'createHistoryTag').mockResolvedValue(first)
    const assign = vi.spyOn(api, 'setSessionTagAssignment').mockResolvedValue({ ...archive, tags: [first], selected: true })
    setup()
    const panel = openArchivePicker()
    const button = await panel.findByRole('button', { name: '新建标签' })
    await waitFor(() => expect(button).toBeEnabled())
    fireEvent.click(button)
    fireEvent.change(panel.getByRole('textbox', { name: '标签名称' }), { target: { value: first.name } })
    fireEvent.click(panel.getByRole('button', { name: '创建' }))
    await waitFor(() => expect(assign).toHaveBeenCalledWith('alice', archive, first.id, true))
    expect(create).toHaveBeenCalledWith('alice', first.name)
    expect(await panel.findByText('已选 1 项')).toBeVisible()
  })

  it('applies one filter by keyboard, supports long names, and clears only the tag', async () => {
    const long = { ...first, name: '很长的标签'.repeat(8) }
    const list = vi.spyOn(api, 'listHistoryTags').mockImplementation(async (_user, _query, offset) =>
      offset === 0 ? { ...listing([long], 0, 1), total: 5 }
        : listing([second, ...[5, 6, 7].map(id => ({ ...second, id, name: '项目' + id }))], 1))
    const { onFavoritesChange, onDateChange } = setup()
    fireEvent.click(screen.getByRole('button', { name: '标签' }))
    const panel = within(screen.getByRole('dialog', { name: '按标签筛选' }))
    fireEvent.click(await panel.findByRole('button', { name: '加载更多' }))
    await panel.findByRole('button', { name: /^机械臂 / })
    fireEvent.keyDown(panel.getByRole('textbox', { name: '搜索标签' }), { key: 'ArrowDown' })
    const row = panel.getByRole('button', { name: new RegExp(`^${long.name} `) })
    expect(row).toHaveFocus()
    fireEvent.click(row)
    expect(screen.queryByRole('dialog', { name: '按标签筛选' })).not.toBeInTheDocument()
    const chip = screen.getByRole('button', { name: `按标签筛选 · ${long.name}` })
    expect(chip).toHaveAttribute('title', long.name)
    expect(chip).toHaveAttribute('aria-pressed', 'true')
    fireEvent.click(screen.getByRole('button', { name: '清除标签筛选' }))
    expect(screen.getByRole('button', { name: '标签' })).toHaveFocus()
    expect(screen.getByRole('button', { name: '收藏' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByText('2026年10月21日')).toBeInTheDocument()
    expect(onFavoritesChange).not.toHaveBeenCalled()
    expect(onDateChange).not.toHaveBeenCalled()
    expect(list).toHaveBeenCalledWith('alice', '', 1, expect.any(AbortSignal))
  })

  it('requires confirmation for deletion, and rename and delete update an active filter', async () => {
    const renamed = { ...first, name: '新名称' }
    let tags = [first, second]
    vi.spyOn(api, 'listHistoryTags').mockImplementation(async () => listing(tags))
    const rename = vi.spyOn(api, 'renameHistoryTag').mockImplementation(async () => {
      tags = [renamed, second]
      return renamed
    })
    const remove = vi.spyOn(api, 'deleteHistoryTag').mockImplementation(async () => {
      tags = [second]
      return { user: 'alice', tag_id: first.id, deleted: true, removed_links: 2 }
    })
    setup(first)
    fireEvent.click(screen.getByRole('button', { name: '按标签筛选 · Kemo 开发' }))
    const panel = within(screen.getByRole('dialog', { name: '按标签筛选' }))
    fireEvent.click(await panel.findByRole('button', { name: '重命名标签 · Kemo 开发' }))
    fireEvent.change(panel.getByRole('textbox', { name: '标签名称' }), { target: { value: renamed.name } })
    fireEvent.click(panel.getByRole('button', { name: '保存' }))
    expect(await screen.findByRole('button', { name: '按标签筛选 · 新名称' })).toBeVisible()
    expect(rename).toHaveBeenCalledWith('alice', first.id, renamed.name)
    fireEvent.click(await panel.findByRole('button', { name: '删除标签 · 新名称' }))
    const confirmation = screen.getByRole('alertdialog', { name: '确认删除标签？' })
    expect(confirmation).toHaveTextContent('不删除任何历史对话')
    expect(remove).not.toHaveBeenCalled()
    fireEvent.click(within(confirmation).getByRole('button', { name: '确认删除' }))
    expect(await screen.findByRole('button', { name: '标签' })).toBeVisible()
    expect(remove).toHaveBeenCalledWith('alice', first.id)
    expect(screen.getByRole('button', { name: '只读查看对话 外部历史' })).toBeVisible()
  })
})
