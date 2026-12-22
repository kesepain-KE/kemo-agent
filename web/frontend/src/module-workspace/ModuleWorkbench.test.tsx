import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { HttpResponse, http } from 'msw'
import { createMemoryRouter, Outlet, RouterProvider } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ModulePanel } from '../components/ModulePanel'
import type { ModulePanelResponse } from '../types/api'
import { server } from '../test/server'
import { ModuleWorkbench } from './ModuleWorkbench'
import { PluginWebHost } from './PluginWebHost'
import { EmbedHost } from './EmbedHost'
import type { WorkspaceItem } from './types'

const item: WorkspaceItem = {
  key: 'global:sample', kind: 'expand', scope: 'global', module: 'sample', title: '真实接口测试模块',
  description: '配置与控制台', health: '正常', valid: true, enabled: true, active_for_main_agent: true,
  error: '', ui_error: '', ui_revision: 'ui-1', authorization_revision: 'auth-1', permission_revision: 'grant-1',
  requested_permissions: ['module.status.read'], granted_permissions: ['module.status.read'],
  default_page: 'overview', actions: [],
  collected_markdown: '原始采集完整正文', injected_markdown: '实际注入片段',
  pages: [{ id: 'overview', label: '总览', type: 'builtin', view: 'overview' }, { id: 'panel', label: '通用配置', type: 'panel' },
    { id: 'console', label: '专属控制台', type: 'web', entry: 'ui/dist/index.html', permissions: ['module.status.read'] },
    { id: 'collection', label: '采集数据', type: 'builtin', view: 'collection' },
    { id: 'injection', label: '注入数据', type: 'builtin', view: 'injection' }],
}
const panel: ModulePanelResponse = {
  user: 'alice', scope: 'global', module: 'sample', panel_error: '', config_revision: 'config-1',
  panel: { schema_version: 1, title: '测试配置', containers: [
    { kind: 'config', title: '连接配置', width: 'full', height: 'h1', values: 'module/values.json', presets: [], current_values: { host: 'before' },
      fields: [{ key: 'host', label: '主机', type: 'string' }] },
  ] },
}
afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

function handlers(kind: 'expand' | 'sense' = 'expand', overrides: Partial<WorkspaceItem> = {}) {
  server.use(
    http.get(`/api/users/alice/module-workspaces/${kind}`, () => HttpResponse.json({
      user: 'alice', kind, items: [{ ...item, ...overrides, kind, key: kind === 'sense' ? 'sense:sample' : item.key }],
      summary: { total: 1, enabled: 1, invalid: 0, injected_tokens: 0 }, registry_revision: 'registry-1',
    })),
    http.get('/api/users/alice/module-workspaces/expand/global/sample/panel', () => HttpResponse.json(panel)),
  )
}
function renderWorkbench(kind: 'expand' | 'sense' = 'expand') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createMemoryRouter([{ path: '/', element: <Outlet context={{ user: 'alice' }} />, children: [
    { path: 'expand', element: <ModuleWorkbench /> }, { path: 'sense', element: <ModuleWorkbench /> }, { path: 'other', element: <p>other</p> },
  ] }], { initialEntries: [`/${kind}?user=alice`] })
  const view = render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>)
  return { ...view, router, client }
}

describe('module workbench', () => {
  it.each(['sense', 'expand'] as const)('%s 导入浮层保留作用域规则和二次确认，预览失败后不可误装旧包', async kind => {
    handlers(kind)
    const scopes: string[] = []
    const install = vi.fn()
    server.use(
      http.post(`/api/users/alice/module-workspaces/${kind}/import/preview`, ({ request }) => {
        const scope = new URL(request.url).searchParams.get('scope')!
        scopes.push(scope)
        if (scopes.length === 2) return HttpResponse.json({ message: '校验失败' }, { status: 400 })
        return HttpResponse.json({
          import_id: 'sample-' + scopes.length, module: 'sample', title: '待安装模块', kind, scope, updating: true,
          files: ['module.yaml', 'main.py'], permissions: ['module.status.read'], entrypoints: ['main.py'],
        })
      }),
      http.post('/api/users/alice/module-workspaces/install/:id', ({ params }) => {
        install(params.id)
        return HttpResponse.json({ ok: true })
      }),
    )
    renderWorkbench(kind)
    const trigger = screen.getByRole('button', { name: '导入模块' })
    fireEvent.click(trigger)
    const dialog = screen.getByRole('dialog', { name: '导入本地模块' })
    expect(dialog.parentElement).toBe(document.body)
    expect(trigger).toHaveAttribute('aria-expanded', 'true')
    expect(dialog).toHaveFocus()
    const scope = within(dialog).queryByRole('combobox', { name: '安装作用域' })
    if (kind === 'sense') {
      expect(scope).toBeNull()
      expect(dialog).toHaveTextContent('全局感知')
    } else {
      expect(scope).toHaveValue('user')
      fireEvent.click(scope!)
      const list = screen.getByRole('listbox')
      expect(list).toHaveFocus()
      fireEvent.keyDown(list, { key: 'Escape' })
      expect(scope).toHaveFocus()
      expect(dialog).toBeVisible()
      fireEvent.click(scope!)
      const shared = within(screen.getByRole('listbox')).getByText('共享')
      fireEvent.pointerDown(shared)
      fireEvent.click(shared)
      expect(scope).toHaveValue('shared')
    }
    const choose = () => fireEvent.change(dialog.querySelector('input[type=file]')!, {
      target: { files: [new File(['zip'], 'sample.zip')] },
    })
    choose()
    await within(dialog).findByRole('button', { name: '确认安装' })
    expect(dialog).toHaveTextContent('更新现有模块')
    expect(dialog).toHaveTextContent('main.py')
    expect(scopes).toEqual([kind === 'sense' ? 'global' : 'shared'])
    if (scope) expect(scope).toBeDisabled()
    choose()
    await within(dialog).findByRole('alert')
    expect(within(dialog).queryByText('确认安装')).toBeNull()
    expect(install).not.toHaveBeenCalled()
    choose()
    fireEvent.click(await within(dialog).findByRole('button', { name: '确认安装' }))
    await screen.findByText('模块安装完成，请审查新页面权限')
    expect(install).toHaveBeenCalledExactlyOnceWith('sample-3')
    expect(trigger).toHaveFocus()
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
  })

  it('导入按钮再次点击、Escape 和外部点击均收起，不改变工作台布局', () => {
    handlers()
    renderWorkbench()
    const trigger = screen.getByRole('button', { name: '导入模块' })
    for (const close of [() => fireEvent.click(trigger), () => fireEvent.keyDown(document, { key: 'Escape' }),
      () => fireEvent.pointerDown(document.body)]) {
      fireEvent.click(trigger)
      expect(screen.getByRole('dialog', { name: '导入本地模块' })).toBeVisible()
      close()
      expect(screen.queryByRole('dialog', { name: '导入本地模块' })).toBeNull()
    }
  })

  it('copies the configured access key only when the native panel copy button is clicked', async () => {
    const copy = vi.fn().mockResolvedValue(undefined)
    const clipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: copy } })
    const requests: unknown[] = []
    handlers()
    server.use(
      http.get('/api/users/alice/module-workspaces/expand/global/sample/panel', () => HttpResponse.json({
        ...panel, panel: { ...panel.panel!, containers: [{
          kind: 'action', title: '访问密钥', width: 'full', height: 'h2',
          controls: [{ type: 'copy', label: '复制访问密钥', command: 'copy_access_key' }],
        }] },
      })),
      http.post('/api/users/alice/module-workspaces/expand/global/sample/panel/action', async ({ request }) => {
        requests.push(await request.json())
        return HttpResponse.json({ result: { clipboard_text: 'test-workspace-access-key' } })
      }),
    )
    const view = renderWorkbench()
    try {
      await screen.findByRole('button', { name: /真实接口测试模块/ })
      fireEvent.click(screen.getByRole('button', { name: '通用配置' }))
      const button = await screen.findByRole('button', { name: '复制访问密钥' })
      expect(requests).toEqual([])
      for (let i = 1; i <= 2; i++) {
        fireEvent.click(button)
        await waitFor(() => expect(copy).toHaveBeenCalledTimes(i))
      }
      expect(requests).toEqual(Array(2).fill({ command: 'copy_access_key', params: {} }))
      expect(copy).toHaveBeenLastCalledWith('test-workspace-access-key')
      expect(screen.queryByText('test-workspace-access-key')).toBeNull()
    } finally {
      if (clipboard) Object.defineProperty(navigator, 'clipboard', clipboard)
      else Reflect.deleteProperty(navigator, 'clipboard')
      view.unmount(); view.router.dispose(); view.client.clear()
    }
  })
  it.each(['expand', 'sense'] as const)('separates %s collection and injection tabs and their content', async kind => {
    handlers(kind)
    const view = renderWorkbench(kind)
    try {
      await screen.findByRole('button', { name: /真实接口测试模块/ })
      const features = within(screen.getByRole('navigation', { name: '模块功能' }))
      expect(features.queryByRole('button', { name: '采集与注入' })).toBeNull()
      fireEvent.click(features.getByRole('button', { name: '采集数据' }))
      expect(await screen.findByText(item.collected_markdown!)).toBeVisible()
      expect(screen.queryByText(item.injected_markdown!)).toBeNull()
      expect(new URLSearchParams(view.router.state.location.search).get('page')).toBe('collection')
      fireEvent.click(features.getByRole('button', { name: '注入数据' }))
      expect(await screen.findByText(item.injected_markdown!)).toBeVisible()
      expect(screen.queryByText(item.collected_markdown!)).toBeNull()
      expect(screen.getByText('注入内容遵循当前数据空间的白名单与上下文预算。')).toBeVisible()
      expect(new URLSearchParams(view.router.state.location.search).get('page')).toBe('injection')
      fireEvent.click(features.getByRole('button', { name: '采集数据' }))
      expect(await screen.findByText(item.collected_markdown!)).toBeVisible()
      expect(screen.queryByText(item.injected_markdown!)).toBeNull()
    } finally { view.unmount(); view.router.dispose(); view.client.clear() }
  })
  it.each(['expand', 'sense'] as const)('shows the %s injection empty state without substituting collected content', async kind => {
    handlers(kind, { injected_markdown: '' })
    const view = renderWorkbench(kind)
    try {
      await screen.findByRole('button', { name: /真实接口测试模块/ })
      fireEvent.click(within(screen.getByRole('navigation', { name: '模块功能' })).getByRole('button', { name: '注入数据' }))
      expect(await screen.findByText('当前未注入')).toBeVisible()
      expect(screen.queryByText(item.collected_markdown!)).toBeNull()
    } finally { view.unmount(); view.router.dispose(); view.client.clear() }
  })
  it.each(['expand', 'sense'] as const)('keeps %s rows compact and searches names without matching descriptions', async kind => {
    handlers(kind)
    const view = renderWorkbench(kind)
    try {
      const list = screen.getByRole('complementary', { name: '模块列表' })
      const row = await within(list).findByRole('button', { name: /真实接口测试模块/ })
      expect(row).not.toHaveTextContent(item.description)
      const metadata = within(row).getByText('全局 · sample').parentElement!
      expect(metadata).toHaveTextContent('已启用')
      expect(metadata).toHaveTextContent('0 tok')
      const search = screen.getByRole('textbox', { name: '搜索模块' })
      fireEvent.change(search, { target: { value: item.description } })
      expect(within(list).queryByRole('button')).toBeNull()
      fireEvent.change(search, { target: { value: '  SAMPLE  ' } })
      expect(within(list).getByRole('button', { name: /真实接口测试模块/ })).toBeVisible()
      fireEvent.change(search, { target: { value: '真实接口' } })
      expect(within(list).getByRole('button', { name: /真实接口测试模块/ })).toBeVisible()
    } finally { view.unmount(); view.router.dispose(); view.client.clear() }
  })
  it('separates scopes, modules and detail tabs, and keeps form state when expanded', async () => {
    handlers()
    const view = renderWorkbench()
    try {
      await screen.findByRole('button', { name: /真实接口测试模块/ })
      expect(within(screen.getByRole('complementary', { name: '模块作用域' })).queryByRole('button', { name: /真实接口测试模块/ })).toBeNull()
      expect(within(screen.getByRole('complementary', { name: '模块列表' })).getByRole('button', { name: /真实接口测试模块/ })).toBeVisible()
      expect(within(screen.getByRole('region', { name: '模块详情' })).getByRole('navigation', { name: '模块功能' })).toBeVisible()
      fireEvent.click(screen.getByRole('button', { name: '通用配置' }))
      const input = await screen.findByRole('textbox', { name: '主机' })
      fireEvent.change(input, { target: { value: 'unsaved-host' } })
      fireEvent.click(screen.getByRole('button', { name: '放大工作区' }))
      expect(screen.getByRole('textbox', { name: '主机' })).toBe(input)
      expect(input).toHaveValue('unsaved-host')
      fireEvent.click(screen.getByRole('button', { name: '恢复布局' }))
      expect(screen.getByRole('textbox', { name: '主机' })).toBe(input)
      fireEvent.click(screen.getByRole('button', { name: '总览' }))
      expect(await screen.findByRole('alertdialog')).toHaveTextContent('放弃未保存')
      fireEvent.click(screen.getByRole('button', { name: '取消' }))
      expect(input).toHaveValue('unsaved-host')
      fireEvent.click(screen.getByRole('button', { name: '总览' }))
      fireEvent.click(screen.getByRole('button', { name: '放弃并继续' }))
      await waitFor(() => expect(screen.queryByRole('textbox', { name: '主机' })).toBeNull())
    } finally { view.unmount(); view.router.dispose(); view.client.clear() }
  })
  it('shows an empty detail area for an empty scope instead of selecting another scope', async () => {
    handlers()
    const view = renderWorkbench()
    try {
      await screen.findByRole('button', { name: /真实接口测试模块/ })
      fireEvent.click(within(screen.getByRole('group', { name: '作用域筛选' })).getByRole('button', { name: /共享/ }))
      await screen.findByText('没有匹配的模块')
      expect(screen.getByRole('region', { name: '模块详情' })).toHaveTextContent('选择一个模块开始管理')
      expect(within(screen.getByRole('complementary', { name: '模块列表' })).queryByRole('button')).toBeNull()
      fireEvent.click(within(screen.getByRole('group', { name: '作用域筛选' })).getByRole('button', { name: /全局/ }))
      expect(await screen.findByRole('button', { name: /真实接口测试模块/ })).toHaveAttribute('aria-pressed', 'true')
      await act(async () => { await view.router.navigate('/expand?user=alice&scope=shared&module=&page=') })
      expect(await screen.findByText('没有匹配的模块')).toBeVisible()
      await act(async () => { await view.router.navigate(-1) })
      expect(await screen.findByRole('button', { name: /真实接口测试模块/ })).toHaveAttribute('aria-pressed', 'true')
    } finally { view.unmount(); view.router.dispose(); view.client.clear() }
  })
  it('refreshing panel status preserves drafts and submits their original config revision', async () => {
    const save = vi.fn(async () => undefined)
    const view = render(<ModulePanel kind="expand" data={panel} emptyText="" onSave={save} onAction={async () => undefined} />)
    const input = screen.getByRole('textbox', { name: '主机' })
    fireEvent.change(input, { target: { value: 'draft' } })
    view.rerender(<ModulePanel kind="expand" data={{ ...panel, config_revision: 'config-2' }} emptyText="" onSave={save} onAction={async () => undefined} />)
    expect(input).toHaveValue('draft')
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }))
    await waitFor(() => expect(save).toHaveBeenCalledWith({ host: 'draft' }, [], 'config-1'))
  })
  it('embeds a local console and preserves it across inventory refresh and expansion', async () => {
    const page = { id: 'console', label: '本机控制台', type: 'embed' as const, action: 'console_link' }
    const overrides = { default_page: 'console', pages: [page] }
    const calls: unknown[] = []
    handlers('expand', overrides)
    server.use(http.post('/api/users/alice/module-workspaces/expand/global/sample/action', async ({ request }) => {
      calls.push(await request.json())
      return HttpResponse.json({ result: { result: { console_url: 'http://127.0.0.1:54321/console?token=private-token' } } })
    }))
    const view = renderWorkbench()
    try {
      const iframe = await screen.findByTitle(`${item.title} · ${page.label}`)
      expect(iframe).toHaveAttribute('src', 'http://127.0.0.1:54321/console?token=private-token')
      expect(iframe).toHaveAttribute('referrerpolicy', 'no-referrer')
      expect(calls).toEqual([{ action: 'console_link', params: {} }])
      expect(screen.queryByText(/private-token/)).toBeNull()
      fireEvent.load(iframe)
      handlers('expand', { ...overrides, health: 'updated', updated_at: 123 })
      await act(async () => { await view.client.invalidateQueries({ queryKey: ['module-workspaces', 'alice', 'expand'] }) })
      expect(screen.getByTitle(`${item.title} · ${page.label}`)).toBe(iframe)
      expect(calls).toHaveLength(1)
      fireEvent.click(screen.getByRole('button', { name: '放大工作区' }))
      expect(screen.getByTitle(`${item.title} · ${page.label}`)).toBe(iframe)
      fireEvent.click(screen.getByRole('button', { name: '重新打开' }))
      await waitFor(() => expect(calls).toHaveLength(2))
      await waitFor(() => expect(screen.getByTitle(`${item.title} · ${page.label}`)).not.toBe(iframe))
    } finally { view.unmount(); view.router.dispose(); view.client.clear() }
  })
  it.each(['javascript:alert(1)', 'file:///console.html', 'https://user:secret@example.com/console', 'not a URL'])('rejects an invalid console address: %s', async url => {
    const page = { id: 'console', label: '本机控制台', type: 'embed' as const, action: 'console_link' }
    server.use(http.post('/api/users/alice/module-workspaces/expand/global/sample/action', () => HttpResponse.json({ result: { console_url: url } })))
    render(<EmbedHost user="alice" item={item} page={page} />)
    expect(await screen.findByRole('alert')).toHaveTextContent('动作没有返回可用的 HTTP/HTTPS 控制台地址')
    expect(screen.queryByTitle(`${item.title} · ${page.label}`)).toBeNull()
    expect(screen.getByRole('button', { name: '重新打开' })).toBeEnabled()
  })
  it.each(['http://10.66.0.2:54321/console', 'https://console.example.com/path?token=private-token', 'http://[2001:db8::1]:54321/console'])('embeds a remote console without an address allowlist: %s', async url => {
    const page = { id: 'console', label: '控制台', type: 'embed' as const, action: 'console_link' }
    server.use(http.post('/api/users/alice/module-workspaces/expand/global/sample/action', () => HttpResponse.json({ result: { console_url: url } })))
    render(<EmbedHost user="alice" item={item} page={page} />)
    expect(await screen.findByTitle(`${item.title} · ${page.label}`)).toHaveAttribute('src', url)
    expect(screen.queryByRole('alert')).toBeNull()
  })
  it('validates iframe source and nonce before forwarding capability requests', async () => {
    const calls: string[] = []
    server.use(
      http.post('/api/users/alice/module-workspaces/expand/global/sample/instances', () => HttpResponse.json({ nonce: 'nonce-1', asset_url: '/module-ui/nonce-1/index.html', ui_revision: 'ui-1', permissions: ['module.status.read'] })),
      http.post('/api/module-ui/instances/nonce-1/rpc', async ({ request }) => { calls.push((await request.json() as { method: string }).method); return HttpResponse.json({ result: { health: 'ready' } }) }),
      http.delete('/api/module-ui/instances/nonce-1', () => HttpResponse.json({ closed: true })),
    )
    const page = item.pages[2]
    const view = render(<PluginWebHost user="alice" item={item} page={page} onDirtyChange={() => undefined} onExpand={() => undefined} />)
    const iframe = await screen.findByTitle(`${item.title} · ${page.label}`) as HTMLIFrameElement
    const request = { protocol: 'kemo.module-ui.v1', kind: 'request', request_id: '1', nonce: 'nonce-1', method: 'module.status.get', params: {} }
    await act(async () => {
      window.dispatchEvent(new MessageEvent('message', { source: window, data: request }))
      window.dispatchEvent(new MessageEvent('message', { source: iframe.contentWindow, data: { ...request, nonce: 'wrong' } }))
    })
    expect(calls).toEqual([])
    await act(async () => { window.dispatchEvent(new MessageEvent('message', { source: iframe.contentWindow, data: request })) })
    await waitFor(() => expect(calls).toEqual(['module.status.get']))
    view.rerender(<PluginWebHost user="alice" item={{ ...item, health: '异常' }} page={page} onDirtyChange={() => undefined} onExpand={() => undefined} />)
    expect(screen.getByTitle(`${item.title} · ${page.label}`)).toBe(iframe)
  })
})
