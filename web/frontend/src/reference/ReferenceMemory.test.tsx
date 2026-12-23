import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Outlet, Route, Routes } from 'react-router-dom'
import { http, HttpResponse } from 'msw'
import { describe, expect, it } from 'vitest'
import userEvent from '@testing-library/user-event'
import { server } from '../test/server'
import { searchSettings } from '../pages/settingsSearchIndex'
import { buildUserDraft } from '../pages/settingsSupport'
import { ReferencePage } from './ReferencePage'
import type { ShellOutletContext } from '../components/appShellTypes'

const tiers = [
  ['seven_days', '七日记忆'], ['one_month', '一月记忆'],
  ['half_year', '半年记忆'], ['permanent', '永久记忆'],
] as const

function renderMemory(path = '/memory') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const context = { user: 'kesepain', sessionId: 's1', chatRunning: false } as ShellOutletContext
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}>
    <Routes><Route element={<Outlet context={context} />}><Route path="*" element={<ReferencePage />} /></Route></Routes>
  </MemoryRouter></QueryClientProvider>)
  return client
}

function mockSearchableMemory() {
  const items = Array.from({ length: 8 }, (_, i) => ({
    tier: 'seven_days', filename: `search-${i}.md`, preview: i === 7 ? 'AbCd 中文搜索目标' : `普通记录 ${i}`,
    weight: 1, created_at: `2026-10-${String(24 - i).padStart(2, '0')}T01:00:00Z`,
    updated_at: `2026-10-${String(24 - i).padStart(2, '0')}T01:00:00Z`,
  }))
  const url = '/api/users/kesepain/memory/summary'
  const response = (rows: typeof items) => HttpResponse.json({
    user: 'kesepain', summary: { total: rows.length, seven_days: rows.length, one_month: 0, half_year: 0, permanent: 0 }, items: rows,
  })
  const queries: string[] = []
  server.use(http.get(url, () => response(items)), http.post(url, async ({ request }) => {
    const { query } = await request.json() as { query: string }
    queries.push(query)
    return response(items.filter(m => m.preview.toLowerCase().includes(query.toLowerCase())))
  }))
  return queries
}

describe('生产记忆页面与接口合同', () => {
  it('画像范围与分层注入分别保存，明确空集合不回填默认层级', () => {
    expect(buildUserDraft({}).memory.portrait_sources).toEqual(['seven_days', 'one_month', 'half_year', 'permanent'])
    for (const portrait_sources of [[], ['permanent']]) {
      const draft = buildUserDraft({ memory: { portrait_sources, tiered_prompt_injection: false } })
      expect(draft.memory.portrait_sources).toEqual(portrait_sources)
      expect(draft.memory.temporary_prompt_injection).toBe(false)
      expect(draft.memory.permanent_prompt_injection).toBe(false)
    }
    const mixed = buildUserDraft({ memory: { tiered_prompt_injection: false, permanent_prompt_injection: true } })
    expect(mixed.memory.temporary_prompt_injection).toBe(false)
    expect(mixed.memory.permanent_prompt_injection).toBe(true)
    for (const [key, title] of [['temporary', '注入临时层级记忆'], ['permanent', '注入永久层级记忆']]) {
      expect(searchSettings('memory.' + key + '_prompt_injection', { windows: true })[0]).toMatchObject({ tab: 'memory', title })
    }
  })

  it('按码点计数；关联带双端修订；暂停清除预览，恢复后重新取正文', async () => {
    const changes: unknown[] = []
    let paused = false, revision = 1
    const path = '/api/users/kesepain/memory'
    const base = { tier: 'seven_days', weight: 0, updated_at: '2026-12-10T12:00:00Z', created_at: '2026-12-10T10:00:00Z' }
    server.use(
      http.get(path + '/summary', () => HttpResponse.json({
        user: 'kesepain', summary: { total: 2, seven_days: 2 }, items: [
          { ...base, id: 'f1', revision, filename: '甲.md', preview: paused ? '' : '正文甲', paused },
          { ...base, id: 'f2', revision: 9, filename: '乙.md', preview: '正文乙' },
        ],
      })),
      http.get(path + '/item', () => HttpResponse.json({ ...base, filename: '甲.md', content: '完整正文甲' })),
      http.post(path + '/query', () => HttpResponse.json({ matches: [] })),
      http.post(path + '/catalog', async ({ request }) => {
        const change = await request.json() as { action: string }
        changes.push(change)
        paused = change.action === 'pause'
        return HttpResponse.json({ status: 'applied', revision: ++revision })
      }),
    )
    renderMemory()
    fireEvent.click(await screen.findByText('甲.md'))
    await screen.findByText('完整正文甲')
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    const editor = document.querySelector('.memory-document-editor')!
    const body = 'x\r\n' + '😀'.repeat(3998)
    fireEvent.input(editor, { target: { value: body } })
    expect(screen.getByText('4000 / 4000')).toBeVisible()
    expect(screen.getByRole('button', { name: '保存' })).toBeEnabled()
    fireEvent.input(editor, { target: { value: body + 'x' } })
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled()
    fireEvent.input(editor, { target: { value: '完整正文甲' } })
    fireEvent.click(screen.getByRole('button', { name: '预览' }))
    fireEvent.click(screen.getByRole('button', { name: /标签与关联/ }))
    fireEvent.change(screen.getByRole('combobox', { name: '关联目标' }), { target: { value: 'f2' } })
    fireEvent.click(screen.getByRole('button', { name: '建立关联' }))
    await waitFor(() => expect(changes).toEqual([{
      action: 'link', id: 'f1', revision: 1, kind: 'related', target: 'f2', target_revision: 9,
    }]))
    await waitFor(() => expect(screen.queryByRole('button', { name: '建立关联' })).not.toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: '暂停使用' }))
    await screen.findByText('已暂停', { selector: '.lr-title' })
    expect(document.body).not.toHaveTextContent('完整正文甲')
    expect(changes[1]).toEqual({ action: 'pause', id: 'f1', revision: 2 })
    fireEvent.click(screen.getByText('甲.md'))
    fireEvent.click(await screen.findByRole('button', { name: '恢复使用' }))
    await waitFor(() => expect(changes[2]).toEqual({ action: 'resume', id: 'f1', revision: 3 }))
    await waitFor(() => expect(screen.queryByText('已暂停', { selector: '.lr-title' })).not.toBeInTheDocument())
    fireEvent.click(screen.getByText('甲.md'))
    await screen.findByText('完整正文甲')
  })

  it('溯源按需加载和翻卡片，刷新可移除失效坐标，保留未保存草稿', async () => {
    mockSearchableMemory()
    const requests: Array<{ archiveId: string | null; offset: string | null }> = []
    const scope = 'seven_days:search-0.md'
    let deleted = false
    server.use(
      http.get('/api/users/kesepain/memory/item', () => HttpResponse.json({ content: '普通记忆正文' })),
      http.get('/api/users/kesepain/memory/sources', ({ request }) => {
        const params = new URL(request.url).searchParams
        expect(params.get('memory_ref')).toBe(scope)
        const archiveId = params.get('archive_id')
        requests.push({ archiveId, offset: params.get('offset') })
        return HttpResponse.json({ memory_ref: scope, tier: 'seven_days', filename: 'search-0.md',
          status: deleted ? 'sources_unavailable' : 'available', has_sources: !deleted, total_archives: deleted ? 0 : 1,
          next_offset: null, archives: deleted ? [] : [{
            archive_id: 'archive-a', source: 'web', session_id: 'conv_a', archive_date: '2026-11-01',
            card_attribution_unresolved: false, next_card_offset: archiveId ? null : 5,
            cards: [{ card_id: archiveId ? 'card_6' : 'card_1', seq: archiveId ? 6 : 1, role: 'user',
              raw_kind: 'user_text', raw_level: 'initial', evidence_date: '2026-11-02' }],
          }],
        })
      }),
    )
    renderMemory()
    fireEvent.click(await screen.findByText('search-0.md'))
    await screen.findByText('普通记忆正文')
    expect(requests).toHaveLength(0)
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    fireEvent.input(document.querySelector('.memory-document-editor')!, { target: { value: '没有保存的草稿' } })
    fireEvent.click(screen.getByRole('button', { name: '溯源' }))
    const sources = screen.getByRole('region', { name: '溯源' })
    expect(await within(sources).findByText('conv_a')).toBeInTheDocument()
    expect(within(sources).getByText(/2026-11-01/)).toBeInTheDocument()
    expect(within(sources).getByText(/#1.*2026-11-02/)).toBeInTheDocument()
    expect(document.querySelector('.memory-document-preview')).not.toBeInTheDocument()
    fireEvent.click(within(sources).getByRole('button', { name: '更多来源卡片' }))
    expect(await within(sources).findByText(/#6.*2026-11-02/)).toBeInTheDocument()
    expect(requests).toEqual([{ archiveId: null, offset: '0' }, { archiveId: 'archive-a', offset: '5' }])
    deleted = true
    fireEvent.click(within(sources).getByRole('button', { name: '刷新来源' }))
    expect(await within(sources).findByText('来源已失效或暂不可用，记忆正文仍保留')).toBeInTheDocument()
    expect(within(sources).queryByText('conv_a')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    expect(document.querySelector('.memory-document-editor')).toHaveValue('没有保存的草稿')
  })

  it('正文尾部或标签命中由后端决定，保留命中摘要、分栏和清空行为', async () => {
    const queries = mockSearchableMemory()
    const user = userEvent.setup()
    renderMemory()
    await screen.findByText('search-0.md')
    const input = screen.getByRole('searchbox')
    await user.type(input, '  尾部目标  ')
    expect(queries).toEqual([])
    const hits = [
      { tier: 'seven_days', filename: 'search-7.md', preview: '末尾上下文：尾部目标' },
      { tier: 'seven_days', filename: 'search-6.md', preview: '其他命中', tags: ['尾部目标'] },
      { tier: 'permanent', filename: 'long.md', preview: '永久记忆尾部目标' },
    ]
    server.use(http.post('/api/users/kesepain/memory/summary', async ({ request }) => {
      expect(await request.json()).toEqual({ query: '尾部目标' })
      return HttpResponse.json({ user: 'kesepain', summary: { total: 3, seven_days: 2, permanent: 1 }, items: hits })
    }))
    await user.keyboard('{Enter}')
    expect(await screen.findByText('search-7.md')).toBeInTheDocument()
    expect(screen.getByText('search-6.md')).toBeInTheDocument()
    expect(screen.getAllByText(/末尾上下文/).length).toBeGreaterThan(0)
    expect(screen.getByRole('button', { name: /七日记忆/ })).toHaveTextContent('2 / 8')
    expect(screen.queryByText('long.md')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /永久记忆/ }))
    expect(screen.getByText('long.md')).toBeInTheDocument()
    expect(screen.queryByText('search-7.md')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /七日记忆/ }))
    await user.clear(input)
    expect(screen.getByText('search-0.md')).toBeInTheDocument()
  })

  it('连续输入不匹配、不重建搜索框，点击右侧放大镜才筛选并回到第一页', async () => {
    mockSearchableMemory()
    const user = userEvent.setup()
    renderMemory()
    await screen.findByText('search-0.md')
    await user.click(screen.getByRole('button', { name: '下一页' }))
    const input = screen.getByRole('searchbox', { name: '搜索记忆内容…' })
    await user.type(input, '  aBcD  ')
    expect(screen.getByRole('searchbox')).toBe(input)
    expect(input).toHaveFocus()
    expect(input).toHaveValue('  aBcD  ')
    expect(document.querySelectorAll('.memory-fragment-list .list-row')).toHaveLength(2)
    expect(screen.getByText('search-6.md')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '搜索' }))
    await waitFor(() => expect(document.querySelectorAll('.memory-fragment-list .list-row')).toHaveLength(1))
    expect(screen.getByText('search-7.md')).toBeInTheDocument()
    expect(screen.queryByText('search-6.md')).not.toBeInTheDocument()
    expect(screen.getByRole('searchbox')).toHaveValue('  aBcD  ')
    expect(screen.getByRole('searchbox')).toHaveFocus()
    await user.click(screen.getByRole('button', { name: '清除搜索' }))
    expect(screen.getByRole('searchbox')).toHaveValue('')
    expect(screen.getByRole('searchbox')).toHaveFocus()
    expect(document.querySelectorAll('.memory-fragment-list .list-row')).toHaveLength(6)
    expect(screen.getByText('search-0.md')).toBeInTheDocument()
  })

  it('支持回车提交，输入法组合确认不会提前执行搜索', async () => {
    const queries = mockSearchableMemory()
    const user = userEvent.setup()
    renderMemory()
    await screen.findByText('search-0.md')
    const input = screen.getByRole('searchbox')
    input.focus()
    fireEvent.compositionStart(input)
    fireEvent.input(input, { target: { value: '中文' } })
    const accepted = fireEvent.keyDown(input, { key: 'Enter', isComposing: true, keyCode: 229 })
    expect(accepted).toBe(false)
    fireEvent.submit(screen.getByRole('search'))
    expect(screen.getByRole('searchbox')).toBe(input)
    expect(input).toHaveValue('中文')
    expect(document.querySelectorAll('.memory-fragment-list .list-row')).toHaveLength(6)
    expect(queries).toEqual([])
    fireEvent.compositionEnd(input)
    await user.keyboard('{Enter}')
    expect(await screen.findByText('search-7.md')).toBeInTheDocument()
    expect(document.querySelectorAll('.memory-fragment-list .list-row')).toHaveLength(1)
    expect(screen.getByRole('searchbox')).toHaveFocus()
  })

  it('排序和重新读取保留输入草稿，但不会把未提交草稿用作筛选条件', async () => {
    mockSearchableMemory()
    const user = userEvent.setup()
    renderMemory()
    await screen.findByText('search-0.md')
    await user.type(screen.getByRole('searchbox'), 'AbCd')
    await user.keyboard('{Enter}')
    await user.type(screen.getByRole('searchbox'), ' 尚未搜索')
    fireEvent.change(screen.getByRole('combobox', { name: '记忆排序' }), { target: { value: 'created_at' } })
    expect(screen.getByRole('searchbox')).toHaveValue('AbCd 尚未搜索')
    expect(screen.getByText('search-7.md')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: '重新读取' }))
    await waitFor(() => expect(screen.getByRole('searchbox')).toHaveValue('AbCd 尚未搜索'))
    expect(screen.getByText('search-7.md')).toBeInTheDocument()
    expect(document.querySelectorAll('.memory-fragment-list .list-row')).toHaveLength(1)
  })

  it('临时重要记忆直接呈现单个只读详情，刷新保留分栏', async () => {
    let writes = 0
    server.use(
      http.get('/api/users/kesepain/memory/important', () => HttpResponse.json({
        user: 'kesepain', path: 'users/kesepain/memory_temporary_important.md',
        content: '# 热画像预览\n\n原有内容保留', size: 120,
        updated_at: '2026-10-12T18:14:00+08:00',
        lifecycle: { status: 'invalid', is_current: false, prompt_eligible: false,
          reason_codes: ['source_missing'], reason: '来源记忆已删除或清理。' },
      })),
      http.put('/api/users/kesepain/memory/important', () => { writes++; return HttpResponse.json({}) }),
      http.delete('/api/users/kesepain/memory/important', () => { writes++; return HttpResponse.json({}) }),
    )
    const client = renderMemory()
    await screen.findByRole('heading', { name: '记忆' })
    fireEvent.click(screen.getByText('临时重要记忆', { selector: '.tier-name' }))
    const detail = screen.getByRole('region', { name: '临时重要记忆详情' })
    expect(await within(detail).findByRole('heading', { name: '热画像预览' })).toBeInTheDocument()
    expect(detail).toHaveTextContent('来源记忆已删除或清理。')
    expect(detail).toHaveTextContent('暂不注入')
    expect(detail).toHaveTextContent('2026-10-12 18:14（+08:00）')
    expect(within(detail).getByRole('button', { name: '更新临时重要记忆' })).toHaveAttribute('title', expect.stringContaining('模型用量'))
    expect(within(detail).getByText('待重建')).toBeInTheDocument()
    expect(screen.queryByText('打开编辑器')).not.toBeInTheDocument()
    expect(screen.queryByText('选择一条记忆')).not.toBeInTheDocument()
    expect(document.querySelector('.memory-layout')).toHaveClass('is-important')
    expect(document.querySelector('.memory-layout')?.children[2]).not.toBeVisible()
    await act(() => client.invalidateQueries({ queryKey: ['reference-page'] }))
    expect(screen.getByRole('region', { name: '临时重要记忆详情' })).toBeInTheDocument()
    expect(writes).toBe(0)
  })

  it('更新时保留旧正文，重读恢复进度，失败后重试只展示已提交的新版本', async () => {
    let status = 'idle'
    let calls = 0
    server.use(
      http.get('/api/users/kesepain/memory/important', () => HttpResponse.json({
        user: 'kesepain', path: 'profile.md', content: status === 'completed' ? '新版本' : '旧版本', size: 9,
        lifecycle: { status: status === 'completed' ? 'valid' : 'invalid', warning_only: status !== 'completed',
          prompt_eligible: true, reason: '来源记忆已到期。', refresh_status: status,
          classification_pending: status === 'partial' ? 3 : 0 },
      })),
      http.post('/api/users/kesepain/memory/important/refresh', () => {
        calls++; status = 'running'
        return HttpResponse.json({ status, started: true }, { status: 202 })
      }),
    )
    const client = renderMemory('/memory?tier=important')
    const reload = () => act(() => client.invalidateQueries({ queryKey: ['memory', 'kesepain'] }))
    const button = await screen.findByRole('button', { name: '更新临时重要记忆' })
    expect(await screen.findByText('依据有变')).toBeInTheDocument()
    expect(screen.getByText(/带提示注入/)).toBeInTheDocument()
    fireEvent.click(button)
    await waitFor(() => expect(calls).toBe(1))
    await reload()
    expect(screen.getByRole('button', { name: '正在更新…' })).toBeDisabled()
    expect(screen.getByText('旧版本')).toBeInTheDocument()
    status = 'failed'
    await reload()
    expect(await screen.findByRole('alert')).toHaveTextContent('已保留原内容')
    expect(screen.getByText('旧版本')).toBeInTheDocument()
    fireEvent.click(button)
    await waitFor(() => expect(calls).toBe(2))
    status = 'completed'
    expect(await screen.findByText('新版本', {}, { timeout: 3500 })).toBeInTheDocument()
    expect(screen.queryByText('旧版本')).not.toBeInTheDocument()
    expect(screen.getByText(/正常注入/)).toBeInTheDocument()
    expect(button).toBeEnabled()
    status = 'partial'
    await reload()
    expect(await screen.findByText('待分类 3 条')).toBeInTheDocument()
    expect(screen.queryByText('上次更新已完成')).not.toBeInTheDocument()
    expect(button).toBeEnabled()
  })

  it.each(tiers)('%s 读取、恢复、保存和删除使用正确层级与文件名', async (tier, label) => {
    const filename = `合同 测试-${tier}.md`
    let content = '原始正文'
    let deleted = false
    let readCount = 0
    const writes: unknown[] = []
    const record = () => ({
      user: 'kesepain', filename, memory_ref: `${tier}:${filename}`, tier,
      weight: 2, preview: content, content, timezone: 'UTC', truncated: false,
      created_at: '2026-10-12T01:00:00Z', updated_at: '2026-10-12T01:00:00Z',
      content_updated_at: '2026-10-12T01:00:00Z', last_used_at: null,
      tier_entered_at: '2026-10-12T01:00:00Z',
      expires_at: tier === 'permanent' ? null : '2026-10-19T01:00:00Z',
      weighted_today: true, weight_locked_today: true,
    })
    server.use(
      http.get('/api/users/kesepain/memory/summary', () => HttpResponse.json({
        user: 'kesepain', summary: { total: deleted ? 0 : 1, seven_days: 0, one_month: 0, half_year: 0,
          permanent: 0, [tier]: deleted ? 0 : 1 }, items: deleted ? [] : [record()],
      })),
      http.get('/api/users/kesepain/memory/item', ({ request }) => {
        const query = new URL(request.url).searchParams
        expect(query.get('tier')).toBe(tier)
        expect(query.get('filename')).toBe(filename)
        readCount++
        return HttpResponse.json(record())
      }),
      http.put('/api/users/kesepain/memory/item', async ({ request }) => {
        expect(new URL(request.url).searchParams.get('filename')).toBe(filename)
        const body = await request.json() as { content: string; tier: string }
        expect(body.tier).toBe(tier)
        writes.push(body); content = body.content
        return HttpResponse.json({ ...record(), updated: true })
      }),
      http.delete('/api/users/kesepain/memory/item', ({ request }) => {
        const query = new URL(request.url).searchParams
        expect(query.get('tier')).toBe(tier)
        expect(query.get('filename')).toBe(filename)
        deleted = true
        return HttpResponse.json({ deleted: true, tier, filename })
      }),
    )
    renderMemory(`/memory?tier=${tier}`)
    fireEvent.click(await screen.findByText(filename))
    await waitFor(() => expect(readCount).toBe(1))
    await waitFor(() => expect(document.querySelector('.memory-document-preview')).toHaveTextContent('原始正文'))
    expect(screen.queryByText('权重规则')).not.toBeInTheDocument()
    expect(screen.getAllByText('2026-10-12 01:00（UTC）').length).toBeGreaterThan(0)
    expect(document.querySelector('.memory-layout')).not.toHaveClass('is-important')
    expect(document.querySelector('.section-title')).toHaveTextContent(label)
    const list = document.querySelector('.memory-fragment-list') as HTMLElement
    const sort = screen.getByRole('combobox', { name: '记忆排序' })
    if (tier === 'permanent') {
      expect(list.querySelector('.weight-bars')).not.toBeInTheDocument()
      expect(within(list).queryByText('权重', { exact: true })).not.toBeInTheDocument()
      expect(within(list).queryByText('权重锁')).not.toBeInTheDocument()
      expect(screen.queryByText('当前权重')).not.toBeInTheDocument()
      expect(within(sort).queryByRole('option', { name: '按权重' })).not.toBeInTheDocument()
    } else {
      expect(list.querySelector('.weight-bars')).toBeInTheDocument()
      expect(within(list).getByText('权重', { exact: true })).toBeInTheDocument()
      expect(within(list).getByText('权重锁')).toBeInTheDocument()
      expect(screen.getByText('当前权重')).toBeInTheDocument()
      expect(within(sort).getByRole('option', { name: '按权重' })).toBeInTheDocument()
    }
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    const editor = document.querySelector<HTMLTextAreaElement>('.memory-document-editor')!
    fireEvent.input(editor, { target: { value: '尚未保存的内容' } })
    fireEvent.click(screen.getByRole('button', { name: '预览' }))
    await waitFor(() => expect(document.querySelector('.memory-document-preview')).toHaveTextContent('尚未保存的内容'))
    expect(screen.getByText('有未保存修改')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '恢复' }))
    await waitFor(() => expect(document.querySelector('.memory-document-preview')).toHaveTextContent('原始正文'))
    expect(readCount).toBe(2)
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    fireEvent.input(document.querySelector('.memory-document-editor')!, { target: { value: '已更新正文' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(writes).toEqual([{ content: '已更新正文', tier }]))
    await screen.findAllByText('记忆已保存')
    fireEvent.click(await screen.findByText(filename))
    await waitFor(() => expect(document.querySelector('.memory-document-preview')).toHaveTextContent('已更新正文'))
    fireEvent.click(screen.getByRole('button', { name: '删除' }))
    const confirm = await screen.findByRole('dialog', { name: '删除此记忆' })
    expect(deleted).toBe(false)
    fireEvent.click(within(confirm).getByRole('button', { name: '删除记忆' }))
    await waitFor(() => expect(deleted).toBe(true))
    await screen.findAllByText('记忆已删除')
  })

  it('新建长期记忆显式写入永久层', async () => {
    let captured: unknown
    server.use(http.put('/api/users/kesepain/memory/item', async ({ request }) => {
      expect(new URL(request.url).searchParams.get('filename')).toMatch(/^memory_\d+\.md$/)
      captured = await request.json()
      return HttpResponse.json({ updated: true })
    }))
    renderMemory()
    const create = await screen.findByRole('button', { name: '新建长期记忆' })
    expect(screen.getByRole('button', { name: '重新读取' })).toBeEnabled()
    expect(screen.queryByRole('button', { name: '记忆整理' })).not.toBeInTheDocument()
    fireEvent.click(create)
    const dialog = screen.getByRole('dialog', { name: '新建长期记忆' })
    fireEvent.input(within(dialog).getByRole('textbox'), { target: { value: '明确长期保留的事实' } })
    fireEvent.click(within(dialog).getByRole('button', { name: '创建' }))
    await waitFor(() => expect(captured).toEqual({ content: '明确长期保留的事实', tier: 'permanent' }))
  })

  it('从临时层按权重排序切入永久层时回到更新时间排序，刷新后仍不展示权重', async () => {
    const items = [
      { tier: 'seven_days', filename: '临时低权重.md', preview: '临时低权重', weight: 1, updated_at: '2026-10-22T01:00:00Z' },
      { tier: 'seven_days', filename: '临时高权重.md', preview: '临时高权重', weight: 9, updated_at: '2026-10-21T01:00:00Z' },
      { tier: 'permanent', filename: '永久新记录.md', preview: '永久新记录', weight: 0, updated_at: '2026-10-22T01:00:00Z' },
      { tier: 'permanent', filename: '永久旧记录.md', preview: '永久旧记录', weight: 99, updated_at: '2026-10-21T01:00:00Z', weighted_today: true },
    ]
    server.use(http.get('/api/users/kesepain/memory/summary', () => HttpResponse.json({
      user: 'kesepain', summary: { total: 4, seven_days: 2, one_month: 0, half_year: 0, permanent: 2 }, items,
    })))
    const client = renderMemory()
    await screen.findByText('临时低权重.md')
    fireEvent.change(screen.getByRole('combobox', { name: '记忆排序' }), { target: { value: 'weight' } })
    expect(document.querySelector('.memory-fragment-list .list-row')).toHaveTextContent('临时高权重.md')
    const permanent = screen.getByRole('button', { name: /永久记忆/ })
    permanent.focus()
    await userEvent.setup().keyboard('{Enter}')
    expect(permanent).toHaveFocus()
    expect(permanent).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: /七日记忆/ })).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByRole('combobox', { name: '记忆排序' })).toHaveValue('updated_at')
    expect(document.querySelector('.memory-fragment-list .list-row')).toHaveTextContent('永久新记录.md')
    expect(document.querySelector('.weight-bars')).not.toBeInTheDocument()
    await act(() => client.invalidateQueries({ queryKey: ['reference-page'] }))
    expect(document.querySelector('.section-title')).toHaveTextContent('永久记忆')
    expect(screen.getByRole('combobox', { name: '记忆排序' })).toHaveValue('updated_at')
    expect(document.querySelector('.weight-bars')).not.toBeInTheDocument()
    fireEvent.click(screen.getByText('七日记忆', { selector: '.tier-name' }))
    expect(screen.getByRole('option', { name: '按权重' })).toBeInTheDocument()
    expect(document.querySelectorAll('.weight-bars')).toHaveLength(2)
  })
})
