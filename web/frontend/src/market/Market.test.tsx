import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { createMemoryRouter, Outlet, RouterProvider } from 'react-router-dom'
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ShellOutletContext } from '../components/appShellTypes'
import { server } from '../test/server'
import { InstallDialog } from './InstallDialog'
import { StorePage } from './StorePage'

const base = '/api/users/alice/store'
const entry = {
  source_id: 'example', source_name: '示例索引', source_trust: 'third_party',
  id: 'garden', name: '园艺记事', summary: '整理种植笔记。', developer: { name: 'Garden Lab' },
  primary_kind: 'skill', kinds: ['knowledge'], version: '1.2.0', compatibility: '>=2.1',
  supported_scopes: ['user'], tags: ['园艺'], issues_url: 'javascript:alert(1)', source_url: 'https://example.test/garden',
}

beforeAll(() => {
  // jsdom does not implement the native dialog methods; the browser smoke test uses its real top layer.
  HTMLDialogElement.prototype.showModal ??= function () { this.setAttribute('open', '') }
  HTMLDialogElement.prototype.close ??= function () { this.removeAttribute('open') }
})

function mount(url = '/store?user=alice&session=alpha') {
  const context = { user: 'alice', sessionId: 'alpha', chatRunning: false } as ShellOutletContext
  const router = createMemoryRouter([{
    path: '/', element: <Outlet context={context} />,
    children: [{ path: 'store/:section?', element: <StorePage /> }],
  }], { initialEntries: [url] })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>)
  return router
}

function serveCatalog() {
  server.use(
    http.get(base + '/catalog', () => HttpResponse.json({ packages: [entry], total: 1, total_pages: 1 })),
    http.get(base + '/favorites', () => HttpResponse.json({ favorites: [] })),
    http.get(base + '/packages/example/garden', () => HttpResponse.json({ package: entry, versions: [entry] })),
  )
}

describe('capability market frontend', () => {
  beforeEach(() => {
    server.use(http.post(base + '/sources/refresh-due', () => HttpResponse.json({ results: [] })))
  })

  it('refreshes published indexes once, preserves search, and brings an out-of-range page back', async () => {
    let removed = false
    let complete!: () => void
    const wait = new Promise<void>(resolve => { complete = resolve })
    const calls: URLSearchParams[] = []
    const refresh = vi.fn(async () => {
      await wait
      removed = true
      return HttpResponse.json({ results: [{ source_id: 'example', outcome: 'refreshed' }] })
    })
    server.use(
      http.get(base + '/catalog', ({ request }) => {
        calls.push(new URL(request.url).searchParams)
        const packages = !removed ? [entry] : calls.at(-1)?.get('page') === '2' ? [] : [{ ...entry, name: '保留的能力' }]
        return HttpResponse.json({ packages, total: removed ? 1 : 19, total_pages: removed ? 1 : 2 })
      }),
      http.get(base + '/favorites', () => HttpResponse.json({ favorites: [] })),
      http.post(base + '/sources/refresh', refresh),
    )
    mount()
    const button = screen.getByRole('button', { name: '刷新索引源' })
    const local = screen.getByRole('button', { name: '导入本地能力包' })
    expect(button.compareDocumentPosition(local) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    await screen.findByRole('button', { name: '园艺记事' })
    await waitFor(() => expect(button).toBeEnabled())
    fireEvent.change(screen.getByRole('textbox', { name: '搜索能力' }), { target: { value: 'garden' } })
    fireEvent.click(screen.getByRole('button', { name: '搜索' }))
    fireEvent.click(await screen.findByRole('button', { name: '下一页' }))
    await waitFor(() => expect(calls.at(-1)?.get('page')).toBe('2'))
    fireEvent.click(button)
    expect(button).toBeDisabled()
    expect(button).toHaveAttribute('aria-busy', 'true')
    fireEvent.click(button)
    try { await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1)) } finally { complete() }
    expect(await screen.findByText('已刷新发布索引')).toBeVisible()
    expect(await screen.findByRole('button', { name: '保留的能力' })).toBeVisible()
    expect(calls.at(-1)?.get('q')).toBe('garden')
    expect(calls.at(-1)?.get('page')).toBe('1')
    expect(screen.queryByRole('button', { name: '园艺记事' })).not.toBeInTheDocument()
  })

  it('chooses a binding scope after selecting a local ZIP, outside the discovery toolbar', async () => {
    serveCatalog()
    const preview = vi.fn(({ request }: { request: Request }) => {
      expect(new URL(request.url).searchParams.get('binding_scope')).toBe('shared')
      return HttpResponse.json({
        preview_id: 'local-preview', action: 'install', name: entry.name, version: entry.version,
        install_scope: 'user', binding_scope: 'shared', targets: ['users/alice/user_skills/user_create/garden'],
      })
    })
    server.use(http.post(base + '/packages/local/preview', preview))
    mount()
    await waitFor(() => expect(screen.getByRole('button', { name: '导入本地能力包' })).toBeEnabled())
    expect(screen.queryByRole('combobox', { name: /绑定作用域/ })).not.toBeInTheDocument()

    fireEvent.change(screen.getByLabelText('选择 ZIP'), {
      target: { files: [new File(['zip'], 'garden.zip', { type: 'application/zip' })] },
    })
    const dialog = within(screen.getByRole('dialog', { name: '导入本地能力包' }))
    expect(dialog.getByText('garden.zip')).toBeVisible()
    expect(preview).not.toHaveBeenCalled()
    const scope = dialog.getByRole('combobox', { name: '绑定作用域' })
    expect(scope).toHaveValue('user')
    fireEvent.change(scope, { target: { value: 'shared' } })
    fireEvent.click(dialog.getByRole('button', { name: '预览安装' }))

    const confirmation = await screen.findByRole('dialog', { name: '安装 · 园艺记事' })
    expect(confirmation).toHaveTextContent('安装作用域：用户')
    expect(confirmation).toHaveTextContent('绑定作用域：共享')
    expect(preview).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('dialog', { name: '导入本地能力包' })).not.toBeInTheDocument()
  })

  it('checks due sources only while visible and leaves the old snapshot non-installable', async () => {
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
    let stale = false
    const check = vi.fn(() => {
      stale = true
      return HttpResponse.json({ results: [{ source_id: 'example', outcome: 'failed' }] })
    })
    const listing = () => stale ? { ...entry, status: 'unavailable' } : entry
    server.use(
      http.post(base + '/sources/refresh-due', check),
      http.get(base + '/catalog', () => HttpResponse.json({
        packages: [listing()], total: 1, total_pages: 1,
        source_errors: stale ? [{ source_id: 'example', status: 'stale', message: '模拟断线' }] : [],
      })),
      http.get(base + '/favorites', () => HttpResponse.json({ favorites: [] })),
      http.get(base + '/packages/example/garden', () => HttpResponse.json({ package: listing(), versions: [] })),
    )
    try {
      mount()
      await screen.findByRole('button', { name: '安装' })
      expect(check).not.toHaveBeenCalled()
      visibility.mockReturnValue('visible')
      act(() => { document.dispatchEvent(new Event('visibilitychange')) })
      expect(await screen.findByText(/模拟断线.*正在显示上次成功刷新的内容/)).toBeVisible()
      expect(screen.getByRole('button', { name: '来源不可用' })).toBeDisabled()
      fireEvent.click(screen.getByRole('button', { name: '园艺记事' }))
      expect(within(await screen.findByRole('dialog')).getByRole('button', { name: '查看安装选项' })).toBeDisabled()
      expect(check).toHaveBeenCalledTimes(1)
    } finally { visibility.mockRestore() }
  })

  it('shows removed favorites without erasing the saved record', async () => {
    let removed = false
    const forget = vi.fn(() => {
      removed = true
      return HttpResponse.json({ ok: true })
    })
    server.use(
      http.get(base + '/favorites', () => HttpResponse.json({
        favorites: removed ? [] : [{ source_id: 'example', package_id: 'garden', source_state: 'unlisted' }],
      })),
      http.delete(base + '/favorites/example/garden', forget),
    )
    mount('/store/favorites?user=alice')
    expect(await screen.findByText(/当前索引不再列出/)).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '取消收藏' }))
    expect(await screen.findByText('暂无收藏')).toBeVisible()
    expect(forget).toHaveBeenCalledTimes(1)
  })

  it('combines the Other tag with types, and opens method text without installing', async () => {
    const item = { ...entry, tags: ['其他', '园艺'], method: { document: 'METHOD.md' } }
    const calls: URLSearchParams[] = []
    const text = '# 整理笔记\n\n<img src="https://example.test/unsafe.png">'
    server.use(
      http.get(base + '/catalog', ({ request }) => {
        calls.push(new URL(request.url).searchParams)
        return HttpResponse.json({ packages: [item], total: 1, total_pages: 1, available_tags: ['其他', '园艺'] })
      }),
      http.get(base + '/favorites', () => HttpResponse.json({ favorites: [] })),
      http.get(base + '/packages/example/garden', () => HttpResponse.json({ package: item, versions: [] })),
      http.get(base + '/packages/example/garden/method', ({ request }) => {
        expect(new URL(request.url).searchParams.get('version')).toBe(item.version)
        return HttpResponse.json({ text, sha256: 'a'.repeat(64) })
      }),
    )
    mount()
    await screen.findByRole('button', { name: '查看方法' })
    const filters = within(screen.getByRole('group', { name: '能力类型' }))
    expect(screen.queryByText('添加标签')).not.toBeInTheDocument()
    expect(within(screen.getByRole('article')).getByText('园艺')).toBeVisible()
    fireEvent.click(filters.getByRole('button', { name: '技能' }))
    fireEvent.click(filters.getByRole('button', { name: '其他' }))
    await waitFor(() => {
      expect(calls.at(-1)?.get('kinds')).toBe('skill')
      expect(calls.at(-1)?.getAll('tags')).toEqual(['其他'])
    })
    fireEvent.click(await screen.findByRole('button', { name: '查看方法' }))
    const dialog = await screen.findByRole('dialog')
    expect(await within(dialog).findByText(/整理笔记/)).toBeVisible()
    expect(dialog.querySelector('pre')?.textContent).toBe(text)
    expect(dialog.querySelector('img')).toBeNull()
    expect(within(dialog).queryByText('安装作用域')).not.toBeInTheDocument()
    expect(within(dialog).queryByRole('button', { name: /执行方法|安装/ })).not.toBeInTheDocument()
  })

  it('preserves user and session on five routes and distinguishes missing API from empty results', async () => {
    server.use(http.get(base + '/catalog', () => HttpResponse.json({
      error: { code: 'not_found', message: '接口不存在' },
    }, { status: 404 })))
    const router = mount()
    expect(await screen.findByRole('alert')).toHaveTextContent('当前服务未接通能力市场接口')
    expect(screen.queryByText('没有匹配的能力')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '导入本地能力包' })).toBeDisabled()
    const nav = within(screen.getByRole('navigation', { name: '能力市场' }))
    expect(nav.getAllByRole('link')).toEqual(['发现', '收藏', '已安装', '高级', '关于']
      .map(name => nav.getByRole('link', { name })))
    expect(router.state.location.pathname).toBe('/store/discover')
    expect(router.state.location.search).toBe('?user=alice&session=alpha')
    fireEvent.click(nav.getByRole('link', { name: '关于' }))
    expect(await screen.findByRole('link', { name: '下载模板' })).toHaveAttribute('href', '/market/kemo-market-template.zip')
    expect(screen.getByRole('img', { name: 'Kemo Index Market' })).toBeVisible()
    expect(screen.getByRole('heading', { name: '自建仓库' })).toBeVisible()
    expect(screen.getByRole('link', { name: '下载索引模板' })).toHaveAttribute('href', '/market/kemo-index-template.json')
    expect(screen.getByRole('heading', { name: '提交社区市场' })).toBeVisible()
    expect(screen.getByRole('link', { name: '提交收录申请' })).toHaveAttribute('href',
      'https://github.com/kesepain-KE/kemo-index-market/issues/new?template=plugin-add.yml')
  })

  it('keeps project links, downloads, and repository copy available on the About page', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    const clipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
    try {
      mount('/store/about?user=alice')
      const about = within(screen.getByRole('region', { name: '关于能力市场' }))
      expect(about.getAllByRole('heading', { level: 2 }).map(heading => heading.textContent))
        .toEqual(['关于能力市场', '项目入口', '发布自己的能力包', '开源许可'])
      expect(about.getByRole('link', { name: 'Kemo Agent' })).toHaveAttribute('target', '_blank')
      expect(about.getByRole('link', { name: '下载索引模板' })).toHaveAttribute('download')
      expect(about.getByRole('link', { name: '下载模板' })).toHaveAttribute('download')
      fireEvent.click(about.getByRole('button', { name: '复制仓库地址格式' }))
      expect(await about.findByRole('status')).toHaveTextContent('已复制')
      expect(writeText).toHaveBeenCalledWith('https://github.com/OWNER/REPO')
    } finally {
      if (clipboard) Object.defineProperty(navigator, 'clipboard', clipboard)
      else Reflect.deleteProperty(navigator, 'clipboard')
    }
  })

  it('submits search explicitly, combines types, resets pagination and blocks unsafe links', async () => {
    serveCatalog()
    const calls: URLSearchParams[] = []
    server.use(http.get(base + '/catalog', ({ request }) => {
      calls.push(new URL(request.url).searchParams)
      return HttpResponse.json({
        packages: [entry, { ...entry, id: 'legacy', name: '旧版园艺', compatible: false }],
        total: 20, total_pages: 2, source_errors: [{ source_id: 'offline', message: 'offline' }],
      })
    }))
    mount()
    expect(await screen.findByRole('button', { name: '园艺记事' })).toBeVisible()
    expect(screen.getByRole('button', { name: '不兼容' })).toBeDisabled()
    expect(screen.getByText('部分索引源暂不可用')).toBeVisible()
    expect(screen.queryByRole('link', { name: '问题追踪' })).not.toBeInTheDocument()
    expect(screen.getAllByRole('link', { name: '源码' })[0]).toHaveAttribute('rel', 'noopener noreferrer')
    fireEvent.change(screen.getByRole('textbox', { name: '搜索能力' }), { target: { value: 'garden' } })
    expect(calls.at(-1)?.has('q')).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: '搜索' }))
    await waitFor(() => expect(calls.at(-1)?.get('q')).toBe('garden'))
    fireEvent.click(await screen.findByRole('button', { name: '下一页' }))
    await waitFor(() => expect(calls.at(-1)?.get('page')).toBe('2'))
    const types = within(screen.getByRole('group', { name: '能力类型' }))
    fireEvent.click(types.getByRole('button', { name: '技能' }))
    fireEvent.click(types.getByRole('button', { name: '知识库' }))
    await waitFor(() => {
      expect(calls.at(-1)?.get('kinds')).toBe('knowledge,skill')
      expect(calls.at(-1)?.get('page')).toBe('1')
      expect(calls.at(-1)?.get('q')).toBe('garden')
    })
  })

  it('uses real previews without empty covers and keeps the full summary in details', async () => {
    const cover = 'https://example.test/garden.png'
    const featured = { ...entry, summary: '记录院子里每个季节的变化。'.repeat(20), images: [cover] }
    server.use(
      http.get(base + '/catalog', () => HttpResponse.json({ packages: [
        { ...entry, id: 'seed', name: '种子清单' }, featured,
      ], total: 2, total_pages: 1 })),
      http.get(base + '/favorites', () => HttpResponse.json({ favorites: [] })),
      http.get(base + '/packages/example/garden', () => HttpResponse.json({ package: featured, versions: [] })),
    )
    mount()
    const [plain, illustrated] = (await screen.findAllByRole('article')).map(card => within(card))
    expect(plain.queryByAltText('')).not.toBeInTheDocument()
    const preview = illustrated.getByAltText('')
    expect(preview).toHaveAttribute('src', cover)
    fireEvent.error(preview)
    expect(illustrated.queryByAltText('')).not.toBeInTheDocument()
    fireEvent.click(illustrated.getByRole('button', { name: featured.name }))
    expect(within(await screen.findByRole('dialog')).getByText(featured.summary)).toBeVisible()
  })

  it('queues only after explicit confirmation, handles a full queue and separates secrets', async () => {
    serveCatalog()
    const writes: Record<string, unknown>[] = []
    server.use(
      http.post(base + '/packages/example/garden/preview', async ({ request }) => {
        expect(await request.json()).toEqual({ version: '1.2.0', install_scope: 'user' })
        return HttpResponse.json({
          preview_id: 'preview-1', action: 'install', name: entry.name, version: entry.version, install_scope: 'user',
          permissions: ['read'], targets: ['users/alice/user_skills/user_create/garden'],
          questions_schema: {
            type: 'object', required: ['city', 'channels'], properties: {
              city: { 'x-ui': 'select', title: '选城市', enum: ['长沙'], allow_custom: true },
              channels: { 'x-ui': 'multiselect', title: '渠道', items: { enum: ['Web'] }, allow_custom: true },
              greeting: { 'x-ui': 'text', title: '问候' },
              note: { 'x-ui': 'textarea', title: '笔记' },
              seed: { 'x-ui': 'number', title: '种子数', minimum: 1, maximum: 20 },
              enabled: { 'x-ui': 'boolean', title: '是否启用', default: true },
            },
          },
          secret_questions_schema: { type: 'object', required: ['secret'], properties: {
            secret: { 'x-ui': 'secret', title: '测试密钥', write_only: true },
          } },
        })
      }),
      http.post(base + '/tasks', async ({ request }) => {
        writes.push(await request.json() as Record<string, unknown>)
        return writes.length === 1 ? HttpResponse.json({
          error: { code: 'queue_full', message: 'queue full' },
        }, { status: 409 }) : HttpResponse.json({ store_task_id: 'task-1' }, { status: 201 })
      }),
    )
    const storage = vi.spyOn(Storage.prototype, 'setItem')
    try {
      mount()
      const preview = async () => {
        fireEvent.click(await screen.findByRole('button', { name: '安装' }))
        const button = await screen.findByRole('button', { name: '预览安装' })
        await waitFor(() => expect(button).toBeEnabled())
        fireEvent.click(button)
        return within(await screen.findByRole('dialog', { name: '安装 · 园艺记事' }))
      }
      let form = await preview()
      fireEvent.click(form.getByRole('button', { name: '取消' }))
      expect(writes).toHaveLength(0)
      form = await preview()
      fireEvent.change(form.getByRole('combobox', { name: '选城市 *' }), { target: { value: 'custom' } })
      fireEvent.change(form.getByRole('textbox', { name: '自定义' }), { target: { value: '郴州' } })
      fireEvent.change(form.getByRole('textbox', { name: '自定义选项（每行一个）' }), { target: { value: '终端' } })
      fireEvent.change(form.getByRole('textbox', { name: '问候' }), { target: { value: '你好' } })
      fireEvent.change(form.getByRole('textbox', { name: '笔记' }), { target: { value: '试种' } })
      fireEvent.change(form.getByRole('spinbutton', { name: '种子数' }), { target: { value: '3' } })
      expect(form.getByRole('combobox', { name: '是否启用' })).toHaveValue('true')
      const secret = form.getByLabelText('测试密钥 *')
      expect(secret).toHaveAttribute('type', 'password')
      fireEvent.change(secret, { target: { value: 'fictitious-secret' } })
      fireEvent.click(form.getByRole('button', { name: '确认并加入安装队列' }))
      expect(await form.findByRole('alert')).toHaveTextContent('安装队列已满')
      expect(secret).toHaveValue('')
      expect(form.getByRole('textbox', { name: '自定义' })).toHaveValue('郴州')
      fireEvent.change(secret, { target: { value: 'fictitious-secret' } })
      fireEvent.click(form.getByRole('button', { name: '确认并加入安装队列' }))
      expect(await screen.findByText('已加入安装队列，可查看实时进度。')).toBeVisible()
      expect(writes).toHaveLength(2)
      expect(writes[1].request_id).toBe(writes[0].request_id)
      expect(writes[0]).toMatchObject({
        answers: { city: '郴州', channels: ['终端'], greeting: '你好', note: '试种', seed: 3, enabled: true },
        secret_answers: { secret: 'fictitious-secret' },
      })
      expect(JSON.stringify(writes[0].answers)).not.toContain('fictitious-secret')
      expect(JSON.stringify(storage.mock.calls)).not.toContain('fictitious-secret')
      expect(document.body).not.toHaveTextContent('fictitious-secret')
    } finally { storage.mockRestore() }
  })

  it('keeps market-managed installs and excludes externally managed and removed items', async () => {
    server.use(
      http.get(base + '/installations', () => HttpResponse.json({ installations: [
        { id: 'managed', source_id: 'example', package_id: 'garden', name: '园艺记事', version: '1.2.0',
          install_scope: 'user', status: 'installed', ownership: 'store', restart_required: true, available_version: '1.3.0', kinds: ['skill'] },
        { id: 'manual', source_id: 'local', package_id: 'handmade', name: '手工技能', version: '1.0',
          install_scope: 'user', status: 'installed', ownership: 'manual', available_version: '1.1', kinds: ['skill'] },
        { id: 'external', source_id: 'local', package_id: 'beijing_time', version: '',
          install_scope: 'global', status: 'installed', ownership: 'external', kinds: ['sense'] },
        { id: 'local-market', source_id: 'local', package_id: 'market-zip', name: '市场导入的 ZIP', version: '1.0',
          install_scope: 'user', status: 'broken', ownership: 'store', kinds: ['skill'] },
        { id: 'removed', source_id: 'example', package_id: 'removed', name: '已卸载的包', version: '1.0',
          install_scope: 'user', status: 'uninstalled', ownership: 'store', kinds: ['skill'] },
      ] })),
      http.get(base + '/tasks', () => HttpResponse.json({ queue_active: true, tasks: [] })),
    )
    mount('/store/installed?user=alice&session=alpha')
    const [managed, local] = await screen.findAllByRole('article')
    expect(screen.getAllByRole('article')).toHaveLength(2)
    expect(within(managed).getByRole('heading', { name: '园艺记事' })).toBeVisible()
    expect(within(managed).getByRole('button', { name: '更新 · v1.3.0' })).toBeEnabled()
    expect(within(managed).getByRole('button', { name: '卸载' })).toBeEnabled()
    expect(within(local).getByRole('heading', { name: '市场导入的 ZIP' })).toBeVisible()
    expect(within(local).getByRole('link', { name: '诊断' })).toHaveAttribute('href', '/store/advanced?user=alice&session=alpha#store-diagnostics')
    expect(await screen.findByRole('button', { name: '重启智能体' })).toBeDisabled()
  })

  it('shows an empty Installed page when only unmanaged components exist', async () => {
    server.use(
      http.get(base + '/installations', () => HttpResponse.json({ installations: [{
        id: 'external', source_id: 'local', package_id: 'beijing_time', version: '',
        install_scope: 'global', status: 'installed', ownership: 'external', kinds: ['sense'],
      }] })),
      http.get(base + '/tasks', () => HttpResponse.json({ queue_active: false, tasks: [] })),
    )
    mount('/store/installed?user=alice')
    expect(await screen.findByText('暂无安装记录')).toBeVisible()
    expect(screen.queryByRole('article')).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: '浏览能力' })).toHaveAttribute('href', '/store/discover?user=alice')
  })

  it('reads installer settings but keeps the card hidden when there is no alternative', async () => {
    const settings = vi.fn(() => HttpResponse.json({
      agent_name: 'capability_installer', default_agent_name: 'capability_installer',
      agents: [{ name: 'capability_installer', eligible: true }, { name: 'other', eligible: false }],
    }))
    server.use(
      http.get(base + '/sources', () => HttpResponse.json({ sources: [] })),
      http.get(base + '/settings', settings),
      http.get(base + '/stats', () => HttpResponse.json({
        succeeded: 1, failed: 0, cancelled: 0, updates: 0, queue_peak: 1, average_duration_seconds: 0,
      })),
      http.get(base + '/diagnostics', () => HttpResponse.json({ checks: [{ name: 'capability_installer', status: 'ready' }] })),
      http.post(base + '/backup/export', () => HttpResponse.json({ relative_path: 'market.zip' })),
    )
    mount('/store/advanced?user=alice')
    const sources = within(screen.getByRole('article', { name: '索引源' }))
    expect(await sources.findByText('暂无索引源')).toBeVisible()
    fireEvent.click(sources.getByRole('button', { name: '新增索引源' }))
    const editor = within(await screen.findByRole('dialog', { name: '新增索引源' }))
    expect(editor.getByRole('textbox', { name: /^URL\b/ })).toBeEnabled()
    fireEvent.click(editor.getByRole('button', { name: '取消' }))

    expect(await within(screen.getByRole('article', { name: '安装统计' })).findByText('安装成功')).toBeVisible()
    expect(screen.queryByText('近 30 天趋势')).not.toBeInTheDocument()
    expect(await within(screen.getByRole('article', { name: '诊断' })).findByText('ready')).toBeVisible()
    const backup = within(screen.getByRole('article', { name: '备份与导入' }))
    expect(backup.getByRole('button', { name: '选择 ZIP' })).toBeEnabled()
    fireEvent.click(backup.getByRole('button', { name: '生成备份' }))
    expect(await backup.findByRole('link', { name: '下载备份' })).toHaveAttribute('download')
    expect(screen.queryByRole('article', { name: '安装／更新／卸载子智能体' })).not.toBeInTheDocument()
    expect(settings).toHaveBeenCalledTimes(1)
  })

  it('submits the literal private index address with its port and rejects credentials', async () => {
    const url = 'http://[fd00:0::1234]:8099/kemo-index.json'
    const sources: unknown[] = []
    const add = vi.fn(async ({ request }: { request: Request }) => {
      const body = await request.json() as { name: string; url: string; enabled: boolean }
      sources.push({ ...body, id: 'lan', status: 'ready', package_count: 1 })
      return HttpResponse.json({ ok: true })
    })
    server.use(
      http.get(base + '/sources', () => HttpResponse.json({ sources })),
      http.post(base + '/sources', add),
      http.get(base + '/settings', () => HttpResponse.json({
        agent_name: 'capability_installer', default_agent_name: 'capability_installer', agents: [],
      })),
      http.get(base + '/stats', () => HttpResponse.json({ succeeded: 0, failed: 0, cancelled: 0, updates: 0, queue_peak: 0 })),
      http.get(base + '/diagnostics', () => HttpResponse.json({ checks: [] })),
    )
    mount('/store/advanced?user=alice')
    await screen.findByText('暂无索引源')
    fireEvent.click(screen.getByRole('button', { name: '新增索引源' }))
    const editor = within(await screen.findByRole('dialog', { name: '新增索引源' }))
    expect(editor.getByText(/显式内网 IP 索引/)).toBeVisible()
    fireEvent.change(editor.getByRole('textbox', { name: '名称' }), { target: { value: '内网商店' } })
    const field = editor.getByRole('textbox', { name: /^URL\b/ })
    fireEvent.change(field, { target: { value: url + '?authorization=fixture' } })
    fireEvent.click(editor.getByRole('button', { name: '保存' }))
    expect(editor.getByRole('alert')).toHaveTextContent('内网来源须填写 IP')
    expect(add).not.toHaveBeenCalled()
    fireEvent.change(field, { target: { value: url } })
    fireEvent.click(editor.getByRole('button', { name: '保存' }))
    expect(await screen.findByText('内网商店')).toBeVisible()
    expect(screen.getByText(/\[fd00::1234\]:8099/)).toBeVisible()
    expect(sources).toEqual([{ id: 'lan', name: '内网商店', url, enabled: true, status: 'ready', package_count: 1 }])
  })

  it('switches to an eligible installer and restores the default using the scoped settings API', async () => {
    let name = 'capability_installer'
    const writes: unknown[] = []
    server.use(
      http.get(base + '/sources', () => HttpResponse.json({ sources: [] })),
      http.get(base + '/stats', () => HttpResponse.json({ succeeded: 0, failed: 0, cancelled: 0, updates: 0, queue_peak: 0 })),
      http.get(base + '/diagnostics', () => HttpResponse.json({ checks: [] })),
      http.get(base + '/settings', () => HttpResponse.json({
        agent_name: name, default_agent_name: 'capability_installer',
        agents: [
          { name: 'capability_installer', eligible: true },
          { name: 'alternate', eligible: true, model: 'fixture-model', version: '1.0.0', execution: 'sync',
            tools: ['store_manage'], input_schema: { type: 'object' }, output_schema: { type: 'object' } },
          { name: 'other', eligible: false, reason: '权限不符' },
        ],
      })),
      http.put(base + '/settings', async ({ request }) => {
        const body = await request.json() as { agent_name: string }
        writes.push(body)
        name = body.agent_name
        return HttpResponse.json({ ok: true })
      }),
    )
    mount('/store/advanced?user=alice')
    const card = within(await screen.findByRole('article', { name: '安装／更新／卸载子智能体' }))
    const selector = card.getByRole('combobox', { name: '安装代理' })
    expect(selector).toHaveValue('capability_installer')
    expect(card.getByRole('option', { name: 'other · 权限不符' })).toBeDisabled()
    expect(card.getByRole('button', { name: '保存' })).toBeDisabled()
    fireEvent.change(selector, { target: { value: 'alternate' } })
    expect(card.getByText('fixture-model')).toBeVisible()
    expect(card.getByText('store_manage')).toBeVisible()
    expect(card.getByText('sync')).toBeVisible()
    expect(card.getByText('1.0.0')).toBeVisible()
    expect(card.getByText('输入与输出合同')).toBeVisible()
    fireEvent.click(card.getByRole('button', { name: '保存' }))
    const restore = await card.findByRole('button', { name: '恢复默认' })
    await waitFor(() => expect(restore).toBeEnabled())
    expect(card.getByRole('button', { name: '保存' })).toBeDisabled()
    fireEvent.click(restore)
    await waitFor(() => expect(selector).toHaveValue('capability_installer'))
    expect(writes).toEqual([{ agent_name: 'alternate' }, { agent_name: 'capability_installer' }])
  })
})

it('requires explicit external deployment consent and sends it only after checking the box', async () => {
  const queued = vi.fn()
  const requests: unknown[] = []
  server.use(http.post(base + '/tasks', async ({ request }) => {
    requests.push(await request.json())
    return HttpResponse.json({ store_task_id: 'setup' })
  }))
  render(<InstallDialog user="alice" onClose={vi.fn()} onQueued={queued} preview={{
    preview_id: 'one', action: 'install', name: 'Example', version: '1', install_scope: 'user',
    permissions: [], targets: [], changes: [], network_domains: [], dependencies: [],
    setup: { component: 'example', guide: 'SETUP.md', guide_sha256: 'f'.repeat(64), summary: 'Prepare Node',
      external_network: true, executes_build: true, starts_service: true },
  }} />)
  const submit = screen.getByRole('button', { name: '确认并加入安装队列' })
  expect(submit).toBeDisabled()
  expect(screen.getByText('Prepare Node')).toBeVisible()
  fireEvent.click(screen.getByRole('checkbox', { name: '允许本次安装后部署外部依赖' }))
  fireEvent.click(submit)
  await waitFor(() => expect(queued).toHaveBeenCalledOnce())
  expect(requests).toEqual([expect.objectContaining({ authorize_setup: true, preview_id: 'one' })])
})
