import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryRouter, MemoryRouter, Outlet, Route, RouterProvider, Routes, useSearchParams } from 'react-router-dom'
import { http, HttpResponse } from 'msw'
import { Blob as NodeBlob } from 'node:buffer'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { server, tokenReportFixture } from '../test/server'
import { getKemoModelCapabilities, getRuntimeStatus } from '../api/client'
import { ReferencePage, loadReferenceData } from './ReferencePage'
import { RuntimeRedirect } from './runtimeModules'
import { FilesPage } from '../pages/FilesPage'
import type { ShellOutletContext } from '../components/appShellTypes'
import type { CronTaskSummary } from '../types/api'

function tasksSnapshot(task: Partial<CronTaskSummary>, user = 'kesepain', activePlans = 0) {
  return { user, plans: [], executions: [], cron_tasks: [task],
    summary: { active_plans: activePlans, waiting_plans: 0, enabled_crons: 0, completed_plans: 0 } }
}

function renderPage(path: string, files = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  const context = { user: 'kesepain', sessionId: 's1', chatRunning: false } as ShellOutletContext
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}>
    <Routes><Route element={<Outlet context={context} />}><Route path="*" element={files ? <FilesPage /> : <ReferencePage />} /></Route></Routes>
  </MemoryRouter></QueryClientProvider>)
  return client
}

describe('样例替换后的生产路由', () => {
  afterEach(() => vi.unstubAllGlobals())
  it('仅在打开存储页时读计数，按采样间隔计算写入速率，进程重启不沿用旧样本', async () => {
    const runtime = await getRuntimeStatus('kesepain', 's1')
    let calls = 0
    server.use(http.get('/api/users/kesepain/runtime/status', ({ request }) => {
      const sections = new URL(request.url).searchParams.get('sections') || ''
      const base = { ...runtime, included_sections: sections.split(',') }
      if (sections !== 'storage') return HttpResponse.json(base)
      calls++
      return HttpResponse.json({ ...base, generated_at: new Date(30_000 * calls).toISOString(),
        storage: { total_bytes: null, disk_free_bytes: 4096, rss_bytes: 1024, read_bytes: null,
          write_bytes: calls * 30 * 1024, process_started_at: calls < 3 ? 1 : 80,
          databases: [
            { key: 'history', state: 'available', main_bytes: 4096, wal_bytes: 1024 },
            { key: 'memory', state: 'missing', main_bytes: null, wal_bytes: 0 },
            { key: 'plans', state: 'unavailable', main_bytes: null, wal_bytes: null },
          ] } })
    }))
    renderPage('/status')
    await screen.findByText('记忆更新')
    expect(calls).toBe(0)
    fireEvent.click(screen.getByRole('button', { name: '存储与性能' }))
    expect(await screen.findByText('5.00 KB')).toBeVisible()
    expect(screen.getByText('未创建')).toBeVisible()
    expect(screen.getByText('读取失败')).toBeVisible()
    expect(screen.queryByText(/KB\/s/)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '刷新' }))
    expect(await screen.findByText('1.00 KB/s')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '刷新' }))
    await screen.findByText('90.0 KB')
    expect(screen.queryByText(/KB\/s/)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Token 消耗' }))
    await screen.findByRole('slider', { name: '24 小时趋势' })
    fireEvent.click(screen.getByRole('button', { name: '刷新' }))
    await waitFor(() => expect(calls).toBe(3))
  })

  it('加载系统提示词不在指标上方插入状态条，慢请求只在当前分区提示', async () => {
    const runtime = await getRuntimeStatus('kesepain', 's1')
    let release!: () => void
    const gate = new Promise<void>(resolve => { release = resolve })
    server.use(http.get('/api/users/kesepain/runtime/status', async ({ request }) => {
      const sections = new URL(request.url).searchParams.get('sections')!.split(',')
      if (sections.includes('prompt')) await gate
      return HttpResponse.json({ ...runtime, included_sections: sections,
        api: { ...runtime.api, configured: true, type: 'chat' },
        system_cron: { ...runtime.system_cron, tasks: [], pending_confirmation_count: 0 } })
    }))
    renderPage('/status?tab=api')
    await screen.findByText('Base URL')
    const prompt = screen.getByRole('button', { name: '系统提示词上下文' })
    try {
      fireEvent.click(prompt)
      expect(document.querySelector('.diagnosis-summary')).toBeNull()
      expect(screen.queryByText('正在读取真实数据…')).toBeNull()
      const hint = await screen.findByText('正在读取真实数据…')
      expect(prompt.compareDocumentPosition(hint) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
      expect(document.querySelector('.diagnosis-summary')).toBeNull()
    } finally { release() }
    await screen.findByText('系统提示词与拼接状态')
    expect(screen.queryByText('正在读取真实数据…')).toBeNull()
    expect(screen.getByRole('button', { name: '系统提示词上下文' })).toBe(prompt)
  })

  it('诊断不把未提供的维护状态视作正常，确认项可以定位至维护页', async () => {
    const runtime = await getRuntimeStatus('kesepain', 's1')
    let pending: number | undefined
    server.use(http.get('/api/users/kesepain/runtime/status', ({ request }) =>
      HttpResponse.json({ ...runtime, included_sections: new URL(request.url).searchParams.get('sections')?.split(','),
        system_cron: { ...runtime.system_cron, pending_confirmation_count: pending } })))
    renderPage('/status?tab=api')
    expect(await screen.findByText('检查未完成')).toBeVisible()
    pending = 2
    fireEvent.click(screen.getByRole('button', { name: '刷新' }))
    fireEvent.click(await screen.findByRole('button', { name: '系统维护任务待确认 2' }))
    expect(screen.getByRole('button', { name: '调度与维护', pressed: true })).toBeVisible()
    pending = 0
    fireEvent.click(screen.getByRole('button', { name: '刷新' }))
    expect(await screen.findByText('已检查的项目未见异常')).toBeVisible()
  })

  it('调度页独立刷新共享请求池，不重建页面或请求完整提示词，切页后停止轮询', async () => {
    const runtime = await getRuntimeStatus('kesepain', 's1')
    let active = 4
    const statusReads: string[] = []
    let poolReads = 0
    server.use(http.get('/api/users/kesepain/runtime/status', ({ request }) => {
      const sections = new URL(request.url).searchParams.get('sections') || ''
      if (sections === 'congestion') poolReads++
      else statusReads.push(sections)
      return HttpResponse.json({ ...runtime, included_sections: sections.split(','), congestion: { ...runtime.congestion,
        provider: { active_requests: active, max_requests: 10, available_requests: 10 - active, waiting_estimate: 1 } } })
    }))
    renderPage('/status?tab=maintenance')
    const pool = await screen.findByRole('group', { name: 'Provider 请求' })
    await within(pool).findByText('4 / 10')
    const page = screen.getByRole('heading', { name: '运行诊断' })
    active = 0
    await waitFor(() => expect(pool).toHaveTextContent('0 / 10'), { timeout: 3500 })
    expect(screen.getByRole('group', { name: 'Provider 请求' })).toBe(pool)
    expect(screen.getByRole('heading', { name: '运行诊断' })).toBe(page)
    expect(statusReads.sort()).toEqual(['api', 'maintenance'])
    expect(poolReads).toBeGreaterThanOrEqual(2)
    fireEvent.click(screen.getByRole('button', { name: '刷新' }))
    await waitFor(() => expect(statusReads).toHaveLength(4))
    expect(screen.getByRole('group', { name: 'Provider 请求' })).toBe(pool)
    fireEvent.click(screen.getByRole('button', { name: 'Token 消耗' }))
    await screen.findByRole('slider', { name: '24 小时趋势' })
    await waitFor(() => expect(screen.queryByRole('group', { name: 'Provider 请求' })).toBeNull())
    const readsAfterUnmount = poolReads
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 1700)) })
    expect(poolReads).toBe(readsAfterUnmount)
  })

  it('手动刷新后才确认成功，切换页签解除确认', async () => {
    const runtime = await getRuntimeStatus('kesepain', 's1')
    runtime.system_cron.pending_confirmation_count = 0
    server.use(http.get('/api/users/kesepain/runtime/status', () => HttpResponse.json(runtime)))
    renderPage('/status?tab=tokens')
    await screen.findByRole('slider', { name: '24 小时趋势' })
    expect(screen.queryByText('已检查的项目未见异常')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '刷新' }))
    expect(await screen.findByText('已检查的项目未见异常')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '用户 API 配置' }))
    await screen.findByText('Base URL')
    expect(screen.queryByText('已检查的项目未见异常')).toBeNull()
  })

  it('提示词按真实字符边界定位，正文中的同名标记和表情不影响跳转', async () => {
    const runtime = await getRuntimeStatus('kesepain', 's1')
    const contents = ['👋\n\n[perception]\n示例', '# 实际感知', '']
    const components = [...runtime.prompt.components, { ...runtime.prompt.components[0], id: 'plugins', name: 'plugins', state: 'empty' }]
    components.forEach((item, i) => { item.chars = Array.from(contents[i]).length })
    runtime.prompt = { ...runtime.prompt, components, content: '[user_soul]\n' + contents[0] + '\n\n[perception]\n' + contents[1] }
    server.use(http.get('/api/users/kesepain/runtime/status', () => HttpResponse.json(runtime)))
    renderPage('/status?tab=prompt')
    const modules = await screen.findByRole('group', { name: '模块' })
    const target = screen.getByRole('heading', { name: '实际感知' }).closest('section')!
    const pane = target.parentElement!
    pane.scrollTo = vi.fn()
    pane.scrollIntoView = vi.fn()
    vi.spyOn(target, 'getBoundingClientRect').mockReturnValue({ top: 512 } as DOMRect)
    const button = within(modules).getByRole('button', { name: /感知数据/, pressed: false })
    fireEvent.click(button)
    expect(pane.scrollTo).toHaveBeenCalledWith(expect.objectContaining({ top: 500 }))
    expect(button).toHaveAttribute('aria-pressed', 'true')
    expect(target).toHaveAttribute('data-selected', 'true')
    expect(within(modules).getByRole('button', { name: /工具插件/, pressed: false })).toBeDisabled()
  })

  it('小时趋势按 24 小时合并展示，零用量的刻度不重复，支持键盘与悬停', async () => {
    const runtime = await getRuntimeStatus('kesepain', 's1')
    const hourly = Array.from({ length: 24 }, () => ({ sent_tokens: 0, received_tokens: 0, cached_tokens: 0, request_count: 0 }))
    runtime.tokens = { ...runtime.tokens, trend: Array(24).fill(0), hourly, total_tokens: 0 }
    server.use(http.get('/api/users/kesepain/runtime/tokens', () => HttpResponse.json(tokenReportFixture(runtime.tokens))))
    renderPage('/status?tab=tokens')
    const plot = await screen.findByRole('slider', { name: '24 小时趋势' })
    expect(screen.queryByText('按小时明细')).not.toBeInTheDocument()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
    expect(plot.querySelectorAll('circle')).toHaveLength(24)
    expect(plot.querySelector('path[stroke]')?.getAttribute('d')).toContain('C')
    expect(plot.previousElementSibling).toHaveTextContent('43210')
    const legend = screen.getByRole('group', { name: '24 小时趋势' })
    const sent = within(legend).getByRole('button', { name: '发送' })
    expect(plot.querySelectorAll('path[data-series]')).toHaveLength(4)
    fireEvent.click(sent)
    expect(sent).toHaveAttribute('aria-pressed', 'true')
    expect(plot.querySelector('[data-series="total"]')).toHaveAttribute('opacity', '0.12')
    expect(plot.querySelector('[data-series="sent_tokens"]')).toHaveAttribute('data-focused', 'true')
    fireEvent.click(sent)
    expect(plot.querySelectorAll('path[opacity="1"]')).toHaveLength(4)
    vi.spyOn(plot, 'getBoundingClientRect').mockReturnValue({ left: 0, width: 230 } as DOMRect)
    fireEvent(plot, new MouseEvent('pointermove', { bubbles: true, clientX: 150 }))
    expect(screen.getByRole('tooltip')).toHaveTextContent('15:00')
    expect(screen.getByRole('tooltip')).toHaveTextContent('缓存命中率—')
    fireEvent.keyDown(plot, { key: 'End' })
    expect(screen.getByRole('tooltip')).toHaveTextContent('23:00')
    expect(plot).toHaveAttribute('aria-valuetext', '23:00 · 0 Tokens')
    fireEvent.keyDown(plot, { key: 'Escape' })
    expect(screen.queryByRole('tooltip')).toBeNull()
  })

  it('运行诊断同屏预览提示词与组件状态，小时图显示刻度和极值', async () => {
    renderPage('/status')
    fireEvent.click(await screen.findByRole('button', { name: '系统提示词上下文' }))
    await screen.findByText('系统提示词与拼接状态')
    expect(await screen.findByRole('heading', { name: '用户人格' })).toBeInTheDocument()
    const modules = screen.getByRole('group', { name: '模块' })
    expect(within(modules).getAllByRole('button', { pressed: false })).toHaveLength(2)
    expect(within(modules).getByRole('button', { name: /用户人格/, pressed: false })).toBeDisabled()
    expect(screen.getByRole('heading', { name: '全局规则' })).toBeVisible()
    expect(screen.queryByRole('button', { name: '拼接组件状态' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Token 消耗' }))
    await screen.findByRole('slider', { name: '24 小时趋势' })
    expect(document.querySelector('.runtime-token-chart')).toHaveTextContent('最高 52 · 最低 8 Tokens')
    expect(document.querySelectorAll('.runtime-token-chart circle')).toHaveLength(10)
    expect(document.querySelector('.runtime-token-chart')).toHaveTextContent('09')
    fireEvent.click(screen.getByRole('button', { name: '外部组件与路由' }))
    expect(await screen.findByText('OneBot 正向 WebSocket')).toBeInTheDocument()
    expect(document.querySelectorAll('.runtime-component-card')).toHaveLength(4)
  })

  it('API 预览按真实配置显示流式、超时、模型路由，未知能力不冒充不支持', async () => {
    const runtime = await getRuntimeStatus('kesepain', 's1')
    Object.assign(runtime.api, { stream: false, timeout: 90, context_tokens: 240000,
      input_modalities: ['text', 'image'], agent_models: { default: 'agent-model' },
      multimodal_models: { vision: 'vision-model' }, multimodal_routing: { vision: 'dedicated' } })
    server.use(http.get('/api/users/kesepain/runtime/status', () => HttpResponse.json(runtime)))
    renderPage('/status')
    fireEvent.click(await screen.findByRole('button', { name: '用户 API 配置' }))
    expect(await screen.findByText('已关闭')).toBeInTheDocument()
    expect(screen.getByText('90 秒')).toBeInTheDocument()
    expect(screen.getByText('240,000 tokens')).toBeInTheDocument()
    expect(screen.getByText('agent-model')).toBeInTheDocument()
    expect(screen.getByText('vision-model')).toBeInTheDocument()
    expect(screen.getByText('dedicated')).toBeInTheDocument()
    expect(screen.getByText(/Chat 协议未提供模型能力声明/)).toBeInTheDocument()
    expect(screen.queryByText('不支持')).not.toBeInTheDocument()
  })

  it.each(['limits', 'extensions'] as const)('运行诊断从 %s 展示真实模型容量，而非 metadata', async (location) => {
    const runtime = await getRuntimeStatus('kesepain', 's1')
    const manifest = await getKemoModelCapabilities('kesepain', runtime.api.model)
    runtime.api.type = 'kemo'
    const limits = { context_window: 1000000, max_input_tokens: 1000000, max_output_tokens: 384000 }
    const capability = {
      ...manifest.capabilities, input_modalities: ['text'], metadata: {},
      limits: location === 'limits' ? limits : { context_window: null },
      extensions: location === 'extensions' ? { limits } : {},
    }
    server.use(
      http.get('/api/users/kesepain/runtime/status', () => HttpResponse.json(runtime)),
      http.get('/api/users/kesepain/provider/model-capabilities', () => HttpResponse.json({
        ...manifest, capabilities: capability,
      })),
    )
    renderPage('/status?tab=api')
    const windowLabel = await screen.findByText('模型上下文窗口')
    expect(windowLabel.closest('.desc-row')).toHaveTextContent('1,000,000 tokens')
    expect(screen.getByText('模型最大输入').closest('.desc-row')).toHaveTextContent('1,000,000 tokens')
    expect(screen.getByText('模型最大输出').closest('.desc-row')).toHaveTextContent('384,000 tokens')
  })

  it('提示词、日志与模型能力悬而未决时，仍可点击同一组诊断标签', async () => {
    const runtime = await getRuntimeStatus('kesepain', 's1')
    const requests: string[] = []
    let logsCanceled = false
    let release!: () => void
    const pending = new Promise<void>(resolve => { release = resolve })
    server.use(
      http.get('/api/users/kesepain/runtime/status', async ({ request }) => {
        const sections = new URL(request.url).searchParams.get('sections') || ''
        requests.push(sections)
        if (sections === 'summary,prompt') await pending
        return HttpResponse.json({ ...runtime, api: { ...runtime.api, type: 'kemo' },
          included_sections: sections === 'external' ? [] : sections.split(',') })
      }),
      http.get('/api/users/kesepain/runtime/logs', async ({ request }) => {
        requests.push('logs')
        request.signal.addEventListener('abort', () => { logsCanceled = true }, { once: true })
        await pending
        return HttpResponse.json({ category: 'all', entries: [], pagination: { page: 1, total_pages: 1 } })
      }),
      http.get('/api/users/kesepain/provider/model-capabilities', async () => {
        requests.push('capabilities')
        await pending
        return HttpResponse.json({ capabilities: { input_modalities: [] } })
      }),
    )
    try {
      renderPage('/status')
      const prompt = screen.getByRole('button', { name: '系统提示词上下文' })
      const tokens = screen.getByRole('button', { name: 'Token 消耗' })
      expect(screen.getByRole('button', { name: '调度与维护', pressed: true })).toBeVisible()
      expect(screen.getByRole('region', { name: '拥塞与并发' })).toBeVisible()
      await waitFor(() => expect([...requests].sort()).toEqual(['api', 'congestion', 'maintenance']))
      expect(screen.getByRole('button', { name: /消息路由/ })).toHaveTextContent('未读取')
      expect(screen.queryByText('无错误通道')).not.toBeInTheDocument()
      fireEvent.click(prompt)
      await waitFor(() => expect(requests).toContain('summary,prompt'))
      expect(screen.queryByText('系统提示词与拼接状态')).not.toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: '运行日志' }))
      await waitFor(() => expect(requests).toContain('logs'))
      expect(screen.getByText('正在读取日志…')).toBeVisible()
      fireEvent.click(screen.getByRole('button', { name: '用户 API 配置' }))
      await waitFor(() => expect(requests).toContain('capabilities'))
      expect(logsCanceled).toBe(true)
      expect(screen.getByText('读取能力中…')).toBeVisible()
      expect(screen.getByText('Base URL')).toBeVisible()
      fireEvent.click(tokens)
      expect(await screen.findByRole('slider', { name: '24 小时趋势' })).toBeVisible()
      expect(screen.getByRole('button', { name: 'Token 消耗' })).toBe(tokens)
      fireEvent.click(screen.getByRole('button', { name: '外部组件与路由' }))
      expect(await screen.findByText('服务端未返回此分区')).toBeVisible()
      expect(screen.queryByText('OneBot 正向 WebSocket')).not.toBeInTheDocument()
    } finally { release() }
  })

  it.each([['another-user', 's1'], ['kesepain', 's2']])('切到 %s/%s 后，不显示迟到的提示词响应', async (user, sessionId) => {
    const runtime = await getRuntimeStatus('kesepain', 's1')
    let oldRequested = false
    let oldAborted = false
    let release!: () => void
    const delayed = new Promise<void>(resolve => { release = resolve })
    server.use(http.get('/api/users/:user/runtime/status', async ({ params, request }) => {
      const query = new URL(request.url).searchParams
      const sections = query.get('sections') || ''
      const session = query.get('session_id')
      const old = params.user === 'kesepain' && session === 's1'
      if (old && sections === 'summary,prompt') {
        oldRequested = true
        request.signal.addEventListener('abort', () => { oldAborted = true }, { once: true })
        await delayed
      }
      return HttpResponse.json({ ...runtime, user: params.user, session_id: session, included_sections: sections.split(','),
        prompt: { ...runtime.prompt, content: old ? '# 旧面板正文' : '# 新面板正文' } })
    }))

    function ScopedOutlet() {
      const [params] = useSearchParams()
      return <Outlet context={{ user: params.get('user')!, sessionId: params.get('session')!, chatRunning: false } satisfies Partial<ShellOutletContext>} />
    }
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const router = createMemoryRouter([{ element: <ScopedOutlet />, children: [{ path: '/status', element: <ReferencePage /> }] }],
      { initialEntries: ['/status?tab=prompt&user=kesepain&session=s1'] })
    const view = render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>)
    try {
      await waitFor(() => expect(oldRequested).toBe(true))
      await act(() => router.navigate(`/status?tab=prompt&user=${user}&session=${sessionId}`))
      expect(await screen.findByRole('heading', { name: '新面板正文' })).toBeVisible()
      await waitFor(() => expect(oldAborted).toBe(true))
      await act(async () => { release() })
      expect(screen.queryByRole('heading', { name: '旧面板正文' })).not.toBeInTheDocument()
      expect(screen.getByRole('heading', { name: '新面板正文' })).toBeVisible()
    } finally {
      release(); view.unmount(); router.dispose(); client.clear()
    }
  })

  it('终端显示实际输出，消息日志保留完整输入输出正文', async () => {
    let terminalReads = 0
    let terminalState: 'ready' | 'empty' | 'error' = 'ready'
    const writeText = vi.fn().mockResolvedValue(undefined)
    const clipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
    const restoreClipboard = () => {
      if (clipboardDescriptor) Object.defineProperty(navigator, 'clipboard', clipboardDescriptor)
      else Reflect.deleteProperty(navigator, 'clipboard')
    }
    server.use(http.get('/api/users/kesepain/runtime/logs', ({ request }) => {
      const category = new URL(request.url).searchParams.get('category') || 'all'
      if (category === 'terminal') {
        terminalReads += 1
        if (terminalState === 'error') return HttpResponse.json({ error: { message: '终端快照读取失败' } }, { status: 503 })
      }
      return HttpResponse.json({
        user: 'kesepain', category, generated_at: '2026-12-14T08:00:00Z',
        entries: category === 'terminal' && terminalState === 'ready' ? [
          { id: 'console:1', category, title: '实际标准输出', detail: '启动终端 · 标准输出', stream: 'stdout', occurred_at: '', source: 'memory' },
          { id: 'console:2', category, title: '实际错误输出', detail: '启动终端 · 标准错误', stream: 'stderr', occurred_at: '', source: 'memory' },
          ...(terminalReads > 1 ? [{ id: 'console:3', category, title: '新增终端输出', stream: 'stdout', occurred_at: '', source: 'memory' }] : []),
        ] : category === 'message' ? [
          { id: 'message-exchange:1', category, title: '测试消息', detail: '输入 / 输出', direction: 'exchange',
            inputs: [{ id: 'message:1', content: '正文第一行\n正文第二行', kind: 'text', status: 'success' }],
            outputs: [{ id: 'message:2', content: '完整回复正文', kind: 'text', status: 'success' }],
            occurred_at: '', source: 'sqlite' },
        ] : [],
        terminal: { loaded_items: terminalState === 'empty' ? 0 : terminalReads > 1 ? 3 : 2, window_size: 300,
          stdout_items: terminalState === 'empty' ? 0 : terminalReads > 1 ? 2 : 1,
          stderr_items: terminalState === 'empty' ? 0 : 1, retention_seconds: 3600 },
        pagination: { page: 1, total_pages: 1 }, source_errors: [],
      })
    }))
    renderPage('/status')
    fireEvent.click(await screen.findByRole('button', { name: '运行日志' }))
    fireEvent.click(screen.getByRole('button', { name: '终端日志' }))
    expect(await screen.findByText('实际标准输出')).toBeInTheDocument()
    expect(screen.getByText('实际错误输出')).toBeInTheDocument()
    expect(screen.queryByText('启动终端 · 标准输出')).not.toBeInTheDocument()
    expect(screen.getByText('OUT')).toBeInTheDocument()
    expect(screen.getByText('ERR')).toBeInTheDocument()
    expect(screen.getByText('快照时间')).toBeInTheDocument()
    expect(screen.queryByText('实时接收')).not.toBeInTheDocument()
    const terminal = document.querySelector('.runtime-terminal')
    const firstRow = terminal?.firstElementChild
    fireEvent.click(screen.getAllByRole('button', { name: '刷新' }).at(-1)!)
    await screen.findByText('新增终端输出')
    expect(document.querySelector('.runtime-terminal')).toBe(terminal)
    expect(terminal?.firstElementChild).toBe(firstRow)
    expect(screen.getByText('3 / 300')).toBeVisible()
    expect(screen.queryByText('实时接收')).not.toBeInTheDocument()
    terminalState = 'error'
    fireEvent.click(screen.getAllByRole('button', { name: '刷新' }).at(-1)!)
    expect(await screen.findByText('终端快照读取失败')).toBeVisible()
    expect(screen.getByText('新增终端输出')).toBeVisible()
    expect(screen.queryByText('实时接收')).not.toBeInTheDocument()
    terminalState = 'empty'
    fireEvent.click(screen.getAllByRole('button', { name: '刷新' }).at(-1)!)
    await waitFor(() => expect(screen.getByText('暂无终端日志')).toBeVisible())
    expect(screen.getByText('0 / 300')).toBeVisible()
    expect(screen.queryByText('新增终端输出')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '消息日志' }))
    expect(await screen.findByText('完整回复正文')).toBeInTheDocument()
    expect(screen.getByText('正文输入')).toBeInTheDocument()
    expect(screen.getByText('正文输出')).toBeInTheDocument()
    expect(document.querySelector('.runtime-message-body pre')?.textContent).toBe('正文第一行\n正文第二行')
    const cards = document.querySelectorAll('.runtime-log-card')
    expect(cards).toHaveLength(1)
    expect(within(cards[0] as HTMLElement).getByRole('region', { name: '正文输入' })).toHaveTextContent('正文第二行')
    expect(within(cards[0] as HTMLElement).getByRole('region', { name: '正文输出' })).toHaveTextContent('完整回复正文')
    fireEvent.click(within(cards[0] as HTMLElement).getByRole('button', { name: '复制日志' }))
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(
      '测试消息\n输入 / 输出\n正文输入\n正文第一行\n正文第二行\n正文输出\n完整回复正文',
    ))
    restoreClipboard()
  })

  it('同卡显示缺失输入或输出、附件与发送失败，不把单边日志冒充完整回复', async () => {
    server.use(http.get('/api/users/kesepain/runtime/logs', ({ request }) => {
      const category = new URL(request.url).searchParams.get('category') || 'all'
      return HttpResponse.json({
        user: 'kesepain', category, entries: [
          { id: 'message-exchange:input', category: 'message', title: '只有输入', direction: 'exchange', source: 'sqlite',
            inputs: [{ content: '附件名.txt', kind: 'file', status: 'success' }], outputs: [] },
          { id: 'message-exchange:output', category: 'message', title: '只有输出', direction: 'exchange', source: 'sqlite', status: 'failed',
            inputs: [], outputs: [{ content: '发送失败的正文', kind: 'system', status: 'failed' }] },
        ],
        pagination: { page: 1, total_pages: 1 }, source_errors: [],
      })
    }))
    renderPage('/status')
    fireEvent.click(await screen.findByRole('button', { name: '运行日志' }))
    fireEvent.click(screen.getByRole('button', { name: '消息日志' }))
    await screen.findByText('发送失败的正文')
    const cards = document.querySelectorAll('.runtime-log-card')
    expect(cards).toHaveLength(2)
    expect(within(cards[0] as HTMLElement).getByText('附件')).toBeInTheDocument()
    expect(within(cards[0] as HTMLElement).getByText('未记录输出')).toBeInTheDocument()
    expect(within(cards[1] as HTMLElement).getByText('未记录输入')).toBeInTheDocument()
    expect(within(cards[1] as HTMLElement).getByText('失败')).toBeInTheDocument()
  })

  it('文件详情在右侧，移除区域说明；换区域清除预览，下载保持原文件接口', async () => {
    server.use(http.get('/api/users/kesepain/files/file_upload', () => HttpResponse.json({
      user: 'kesepain', scope: 'file_upload', root: 'users/kesepain/file_upload', path: '', search: '',
      summary: { total_files: 1, total_dirs: 0, total_size: 64 },
      pagination: { page: 1, page_size: 6, total_items: 1, total_pages: 1, has_previous: false, has_next: false },
      entries: [{ name: 'sample.png', relative_path: 'sample.png', parent_path: '', extension: '.png',
        type: 'file', size: 64, child_count: 0, updated_at: 1 }],
    })))
    renderPage('/files', true)
    const checkbox = await screen.findByRole('checkbox', { name: '选择 sample.png' })
    const head = document.querySelector('.reference-file-card .linked-head')!
    const progress = head.querySelector('.ratio-mark circle:last-child')!
    expect(progress).toHaveAttribute('stroke-dashoffset', '1')
    fireEvent.click(checkbox)
    expect(head).toHaveAttribute('data-complete', 'true')
    expect(progress).toHaveAttribute('stroke-dashoffset', '0')
    expect(screen.getByText('已选择 1 项')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '取消选择' }))
    expect(head).toHaveAttribute('data-linked', 'false')
    expect(progress).toHaveAttribute('stroke-dashoffset', '1')
    expect(document.querySelector('.reference-file-note')).toBeNull()
    expect(document.querySelector('.files-split > .file-list-column')).not.toBeNull()
    expect(document.querySelector('.files-split > .file-detail-column')).not.toBeNull()
    fireEvent.click(document.querySelector('.reference-file-main')!)
    expect(document.querySelector('.file-detail-column img')).toHaveAttribute('src',
      '/api/users/kesepain/files/file_upload/preview?path=sample.png')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: '下载' })).toHaveAttribute('href',
      '/api/users/kesepain/files/file_upload/download?path=sample.png')
    fireEvent.click(screen.getByRole('button', { name: '全局临时区' }))
    expect(screen.queryByRole('button', { name: '放大预览' })).not.toBeInTheDocument()
    expect(screen.getByText('选择一个文件')).toBeInTheDocument()
  })
  it.each([
    ['/tasks', '任务中枢'], ['/knowledge', '知识库'], ['/memory', '记忆'],
    ['/agents', '子智能体'], ['/skills', '工具与技能'], ['/sense', '感知'],
    ['/expand', '拓展'], ['/status', '运行诊断'],
  ])('%s 使用真实响应渲染样例页面', async (path, title) => {
    renderPage(path)
    expect(await screen.findByRole('heading', { name: title })).toBeInTheDocument()
    expect(screen.queryByText(/页面渲染失败/)).not.toBeInTheDocument()
    expect(screen.queryByText(/\[object Object\]/)).not.toBeInTheDocument()
  })

  it('旧运行模块链接转到子智能体并保留会话与锚点', async () => {
    const router = createMemoryRouter([
      { path: '/runtime', element: <RuntimeRedirect /> }, { path: '/agents', element: <div>已跳转</div> },
    ], { initialEntries: ['/runtime?user=alice&session=current#detail'] })
    render(<RouterProvider router={router} />)
    await screen.findByText('已跳转')
    expect(router.state.location).toMatchObject({ pathname: '/agents', search: '?user=alice&session=current', hash: '#detail' })
    expect(router.state.historyAction).toBe('REPLACE')
  })

  it('子智能体六条分页，筛选回到首页，详情渲染 Markdown 并移除文件清单', async () => {
    server.use(http.get('/api/users/kesepain/agents', () => HttpResponse.json({
      user: 'kesepain', summary: { total: 8, enabled: 8, global: 7, user: 1 },
      agents: Array.from({ length: 8 }, (_, i) => ({
        name: `agent-${i}`, version: '1.0', enabled: true, source: i === 7 ? 'user' : 'global',
        description: '**格式化定义**', trigger: '## 触发条件\n\n- 明确目标',
        rules: '# 行为规则\n\n1. 保留事实\n2. 验证结果\n\n`安全执行`',
        executor: 'executor.py:execute', execution: 'sync', model_profile: 'cheap', exposure: 'tool',
        root: `agents/agent-${i}`, files: [{ relative_path: 'should-not-display.md', size: 128, updated_at: 1 }],
      })),
    })))
    renderPage('/agents')
    await screen.findByRole('heading', { name: '行为规则' })
    expect(document.querySelectorAll('.agent-item')).toHaveLength(6)
    expect(document.querySelector('.agents-split .doc-content strong')).toHaveTextContent('格式化定义')
    expect(screen.getByRole('heading', { name: '触发条件' })).toBeInTheDocument()
    expect(document.querySelector('.agents-split .doc-content ol')).toHaveTextContent('验证结果')
    expect(screen.queryByText(/文件清单/)).not.toBeInTheDocument()
    expect(screen.queryByText('should-not-display.md')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '下一页' }))
    expect(document.querySelectorAll('.agent-item')).toHaveLength(2)
    expect(document.querySelector('.editor-title')).toHaveTextContent('agent-6')
    const search = screen.getByRole('searchbox')
    search.focus()
    fireEvent.input(search, { target: { value: 'agent-0' } })
    expect(search).toHaveFocus()
    expect(search).toHaveValue('agent-0')
    expect(document.querySelectorAll('.agent-item')).toHaveLength(1)
    expect(document.querySelector('.editor-title')).toHaveTextContent('agent-0')
    expect(screen.queryByRole('button', { name: '下一页' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '清除搜索' }))
    expect(document.querySelectorAll('.agent-item')).toHaveLength(6)
    fireEvent.click(screen.getByRole('button', { name: '下一页' }))
    fireEvent.click(screen.getByRole('button', { name: '全局层 7' }))
    expect(document.querySelectorAll('.agent-item')).toHaveLength(6)
    expect(screen.getByRole('button', { name: '上一页' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '用户层 1' }))
    expect(document.querySelectorAll('.agent-item')).toHaveLength(1)
    expect(document.querySelector('.editor-title')).toHaveTextContent('agent-7')
    fireEvent.input(search, { target: { value: 'missing' } })
    expect(document.querySelectorAll('.agent-item')).toHaveLength(0)
    expect(screen.getByText('暂无可查看的子智能体')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '删除用户包' })).not.toBeInTheDocument()
  })

  it('工具与技能六条分页，右侧详情随页同步，分类和路径搜索重置分页', async () => {
    server.use(http.get('/api/users/kesepain/skills', () => HttpResponse.json({
      user: 'kesepain', summary: { registered: 7, enabled: 7, user: 1, shared: 0, core: 7 },
      catalog_summary: { total: 8, enabled: 8, builtin: 7, shared: 0, agent_generated: 0, user_created: 1 },
      prompt_summary: { registered: 1, active: 1, user: 1, shared: 0 },
      tools: [], prompt_skills: [],
      items: Array.from({ length: 8 }, (_, i) => ({
        id: `skill-${i}`, name: `skill-${i}`, title: `技能-${i}`,
        description: '**插件说明**', category: i === 7 ? 'user_created' : 'builtin',
        version: '1', enabled: true, editable: i === 7, toggleable: false, downloadable: false,
        path: i === 7 ? 'users/kesepain/user_skills/manual' : `plugins/skill-${i}`,
      })),
    })))
    renderPage('/skills')
    await screen.findByRole('heading', { name: '工具与技能' })
    expect(document.querySelector('.skills-split')).toHaveClass('split')
    expect(document.querySelectorAll('.skill-item')).toHaveLength(6)
    expect(document.querySelector('.editor-title')).toHaveTextContent('技能-0')
    expect(await screen.findByRole('heading', { name: 'skill-0' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '下一页' }))
    expect(document.querySelectorAll('.skill-item')).toHaveLength(2)
    expect(document.querySelector('.editor-title')).toHaveTextContent('技能-6')
    fireEvent.click(screen.getByRole('button', { name: '基础插件 7' }))
    expect(document.querySelectorAll('.skill-item')).toHaveLength(6)
    expect(screen.getByRole('button', { name: '上一页' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '下一页' }))
    const search = screen.getByRole('searchbox')
    search.focus()
    fireEvent.input(search, { target: { value: 'plugins/skill-0' } })
    expect(search).toHaveFocus()
    expect(search).toHaveValue('plugins/skill-0')
    expect(document.querySelectorAll('.skill-item')).toHaveLength(1)
    expect(document.querySelector('.editor-title')).toHaveTextContent('技能-0')
    expect(screen.queryByRole('button', { name: '下一页' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '清除搜索' }))
    fireEvent.click(screen.getByRole('button', { name: '用户自建 1' }))
    expect(document.querySelectorAll('.skill-item')).toHaveLength(1)
    expect(await screen.findByRole('heading', { name: 'skill-7' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    fireEvent.input(document.querySelector('textarea')!, { target: { value: '# 尚未保存的修改' } })
    fireEvent.click(screen.getByRole('button', { name: '预览' }))
    expect(await screen.findByRole('heading', { name: '尚未保存的修改' })).toBeInTheDocument()
    fireEvent.input(search, { target: { value: 'missing' } })
    expect(document.querySelectorAll('.skill-item')).toHaveLength(0)
    expect(screen.getByText('暂无可查看的技能')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '保存' })).not.toBeInTheDocument()
  })

  it.each(['builtin', 'shared', 'agent_generated', 'user_created'])('%s 预览通过文档接口完整渲染 SKILL.md，而非目录摘要', async category => {
    const name = category === 'agent_generated' ? 'agent_create/full' : category === 'user_created' ? 'user_create/full' : 'full'
    const editable = ['agent_generated', 'user_created'].includes(category)
    let requestedName = ''
    const content = '# 完整技能文档\n\n**正文说明**\n\n'
      + Array.from({ length: 80 }, (_, i) => `- 文档条目 ${i}`).join('\n')
      + '\n\n| 字段 | 值 |\n| --- | --- |\n| 全部内容 | 保留 |\n\n```json\n{"tool": "complete"}\n```\n\n## 文档最后一节\n\n末尾也需要完整显示。'
    server.use(
      http.get('/api/users/kesepain/skills', () => HttpResponse.json({
        user: 'kesepain', summary: { registered: 1, enabled: 1, user: 0, shared: 0, core: 1 },
        catalog_summary: { total: 1, enabled: 1, [category]: 1 },
        prompt_summary: { registered: 1, active: 1, user: 1, shared: 0 },
        tools: [], prompt_skills: [],
        items: [{ id: `${category}:${name}`, category, name, title: '测试技能', path: `skills/${name}`,
          description: '目录只提供摘要', enabled: true, editable, toggleable: false, downloadable: false }],
      })),
      http.get('/api/users/kesepain/skills/:category/document', ({ params, request }) => {
        expect(params.category).toBe(category)
        requestedName = new URL(request.url).searchParams.get('name') || ''
        return HttpResponse.json({ user: 'kesepain', category, name, path: `skills/${name}/SKILL.md`, content, editable })
      }),
    )
    renderPage('/skills')
    await screen.findByRole('heading', { name: '文档最后一节' })
    expect(requestedName).toBe(name)
    const preview = screen.getByRole('region', { name: 'SKILL.md 预览' })
    expect(preview).toHaveClass('doc-content', 'skill-document-preview')
    expect(preview.querySelectorAll('li')).toHaveLength(80)
    expect(preview.querySelector('table')).toHaveTextContent('全部内容')
    expect(preview.querySelector('pre code')).toHaveTextContent('{"tool": "complete"}')
    expect(preview.querySelector('strong')).toHaveTextContent('正文说明')
    expect(preview).toHaveTextContent('末尾也需要完整显示。')
    expect(preview).not.toHaveTextContent('目录只提供摘要')
    expect(screen.queryByText('管理权限')).not.toBeInTheDocument()
    if (editable) expect(screen.getByRole('button', { name: '编辑' })).toBeEnabled()
    else expect(screen.getByRole('button', { name: '编辑' })).toBeDisabled()
  })

  it('技能文档读取失败保留错误和重新读取入口，不能保存空正文', async () => {
    let fail = true
    server.use(http.get('/api/users/kesepain/skills/user_created/document', () => fail
      ? HttpResponse.json({ error: { message: '文档暂时无法读取', code: 'unavailable' } }, { status: 503 })
      : HttpResponse.json({ content: '# 恢复后的完整文档\n\n正文结尾。', editable: true })))
    renderPage('/skills')
    fireEvent.click(await screen.findByText('用户自建技能'))
    expect(await screen.findByRole('alert')).toHaveTextContent('文档暂时无法读取')
    expect(screen.getByRole('button', { name: '编辑' })).toBeDisabled()
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled()
    fail = false
    fireEvent.click(screen.getByRole('button', { name: '重新读取' }))
    expect(await screen.findByRole('heading', { name: '恢复后的完整文档' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '编辑' })).toBeEnabled()
    expect(screen.getByRole('button', { name: '保存' })).toBeEnabled()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('感知预览移至右侧，完整渲染采集与实际注入，通过小标签切换用户操作', async () => {
    const data = (await loadReferenceData('/sense', 'kesepain', 's1')).sense
    const collected = '# 完整采集信息\n\n| 项目 | 值 |\n| --- | --- |\n| 数据 | 采集值 |\n\n'
      + Array.from({ length: 60 }, (_, i) => `- 采集条目 ${i}`).join('\n') + '\n\n采集末尾。'
    const injected = '# 实际注入信息\n\n**选定片段**\n\n注入末尾。'
    data.sources[0].collected_markdown = collected
    data.sources[0].injected_markdown = injected
    data.injection.content = '# 全局注入正文\n\n' + injected
    data.injection.preview = '这是截断摘要，不能用于正文预览'
    server.use(http.get('/api/users/kesepain/sense', () => HttpResponse.json(data)))
    renderPage('/sense')
    await screen.findByRole('heading', { name: '全局注入正文' })
    expect(document.querySelector('.sense-layout')).toBeInTheDocument()
    expect(screen.queryByText('注册说明')).not.toBeInTheDocument()
    expect(screen.queryByText(/文件热加载：修改后/)).not.toBeInTheDocument()
    const global = screen.getByRole('region', { name: '全局感知注入预览' })
    expect(global).toHaveTextContent('注入末尾。')
    expect(global).not.toHaveTextContent('这是截断摘要')
    fireEvent.click(screen.getByRole('button', { name: '模块详情' }))
    await screen.findByRole('heading', { name: '完整采集信息' })
    await within(screen.getByRole('region', { name: '系统提示词注入片段' }))
      .findByRole('heading', { name: '实际注入信息' })
    const collectedPreview = screen.getByRole('region', { name: '模块采集信息' })
    const injectedPreview = screen.getByRole('region', { name: '系统提示词注入片段' })
    expect(collectedPreview.querySelectorAll('li')).toHaveLength(60)
    expect(collectedPreview.querySelector('table')).toHaveTextContent('采集值')
    expect(collectedPreview).toHaveTextContent('采集末尾。')
    expect(injectedPreview.querySelector('strong')).toHaveTextContent('选定片段')
    expect(injectedPreview).toHaveTextContent('注入末尾。')
    expect(injectedPreview).not.toHaveTextContent('采集末尾。')
    expect(document.querySelector('.sense-document-grid')?.children).toHaveLength(2)
    expect(screen.queryByRole('region', { name: '用户操控组件' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '用户操作' }))
    expect(await screen.findByText('此感知模块无可控组件')).toBeInTheDocument()
    expect(screen.getByRole('switch', { name: '当前用户白名单' })).toHaveAttribute('aria-checked', 'true')
    expect(screen.getByRole('button', { name: '刷新采集' }).closest('.sense-detail-tabs')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '删除模块' }).closest('.sense-module-actions')).toBeInTheDocument()
    expect(document.querySelectorAll('.sense-module-actions button.btn')).toHaveLength(1)
    expect(screen.queryByRole('region', { name: '模块采集信息' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '注入数据' }))
    expect(await screen.findByRole('heading', { name: '完整采集信息' })).toBeInTheDocument()
    expect(screen.queryByRole('switch')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '刷新采集' }).closest('.sense-detail-tabs')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '全局注入' }))
    expect(await screen.findByRole('heading', { name: '全局注入正文' })).toBeInTheDocument()
  })

  it('感知用户操作保留白名单、刷新及删除确认接口，刷新后保持详情标签', async () => {
    const data = (await loadReferenceData('/sense', 'kesepain', 's1')).sense
    let refreshed = 0
    let enabled: unknown
    let deleted = 0
    server.use(
      http.get('/api/users/kesepain/sense', () => HttpResponse.json({
        ...data, sources: data.sources.map((s: Record<string, unknown>) => ({
          ...s, whitelisted: enabled === undefined ? true : enabled,
          recent_update: `更新时间 ${refreshed}`,
        })),
      })),
      http.patch('/api/users/kesepain/sense/runtime/enabled', async ({ request }) => {
        enabled = (await request.json() as { enabled: boolean }).enabled
        return HttpResponse.json({ updated: true })
      }),
      http.post('/api/users/kesepain/sense/runtime/refresh', () => {
        refreshed += 1
        return HttpResponse.json({ updated: true })
      }),
      http.delete('/api/users/kesepain/sense/runtime', () => {
        deleted += 1
        return HttpResponse.json({ deleted: true })
      }),
    )
    renderPage('/sense')
    fireEvent.click(await screen.findByRole('button', { name: '模块详情' }))
    fireEvent.click(screen.getByRole('button', { name: '用户操作' }))
    fireEvent.click(screen.getByRole('switch', { name: '当前用户白名单' }))
    await waitFor(() => expect(enabled).toBe(false))
    await waitFor(() => expect(document.querySelector('.reference-page-host')).not.toHaveAttribute('aria-busy'))
    await waitFor(() => expect(screen.getByRole('switch', { name: '当前用户白名单' })).toHaveAttribute('aria-checked', 'false'))
    fireEvent.click(screen.getByRole('button', { name: '刷新采集' }))
    await waitFor(() => expect(refreshed).toBe(1))
    await waitFor(() => expect(document.querySelector('.sense-status-grid')).toHaveTextContent('更新时间 1'))
    expect(screen.getByRole('button', { name: '用户操作' })).toHaveClass('is-active')
    fireEvent.click(screen.getByRole('button', { name: '删除模块' }))
    const dialog = screen.getByRole('dialog', { name: '删除全局感知模块' })
    expect(dialog).toHaveTextContent('sense/runtime')
    fireEvent.click(within(dialog).getByRole('button', { name: '取消' }))
    expect(deleted).toBe(0)
  })

  it('感知用户操作中的真实配置组件按需读取和保存，并复用采集刷新接口', async () => {
    const panel = {
      schema_version: 1, title: '感知用户设置', containers: [{
        kind: 'config', title: '采集参数', width: 'full', height: 'h1', values: 'module/user_values.json',
        fields: [{ key: 'window', label: '采集窗口', type: 'number', default: 5, min: 1, max: 60 }],
        presets: [], current_values: { window: 5 },
      }],
    }
    let reads = 0
    let refreshed = 0
    let saved: Record<string, unknown> | undefined
    server.use(
      http.get('/api/users/kesepain/sense/runtime/panel', () => {
        reads += 1
        return HttpResponse.json({ user: 'kesepain', module: 'runtime', panel, panel_error: '' })
      }),
      http.put('/api/users/kesepain/sense/runtime/panel', async ({ request }) => {
        saved = await request.json() as Record<string, unknown>
        return HttpResponse.json({ user: 'kesepain', module: 'runtime', panel, panel_error: '', saved: true })
      }),
      http.post('/api/users/kesepain/sense/runtime/refresh', () => {
        refreshed += 1
        return HttpResponse.json({ updated: true })
      }),
    )
    renderPage('/sense')
    fireEvent.click(await screen.findByRole('button', { name: '模块详情' }))
    expect(reads).toBe(0)
    fireEvent.click(screen.getByRole('button', { name: '用户操作' }))
    const field = await screen.findByRole('spinbutton', { name: '采集窗口' })
    fireEvent.change(field, { target: { value: '12' } })
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }))
    await waitFor(() => expect(saved).toEqual({ values: { window: 12 }, clear_secrets: [] }))
    await waitFor(() => expect(refreshed).toBe(1))
    expect(screen.getByRole('button', { name: '用户操作' })).toHaveClass('is-active')
  })

  it('被过滤的感知保留采集预览，实际注入不使用采集正文兜底', async () => {
    const data = (await loadReferenceData('/sense', 'kesepain', 's1')).sense
    Object.assign(data.sources[0], { whitelisted: false, active_for_main_agent: false, injected_markdown: '', injected_tokens: 0 })
    Object.assign(data.injection, { enabled: false, content: '', injected_items: 0 })
    server.use(http.get('/api/users/kesepain/sense', () => HttpResponse.json(data)))
    renderPage('/sense')
    await screen.findByText('（当前没有注入内容）')
    fireEvent.click(screen.getByRole('button', { name: '模块详情' }))
    expect(await screen.findByRole('heading', { name: '运行时采集' })).toBeInTheDocument()
    const injectedPreview = screen.getByRole('region', { name: '系统提示词注入片段' })
    expect(await within(injectedPreview).findByText('（该模块当前没有注入内容）')).toBeInTheDocument()
    expect(injectedPreview).not.toHaveTextContent('CPU 使用率')
  })

  it('一次性分钟时刻只补一次秒数', async () => {
    let captured: Record<string, unknown> | undefined
    server.use(http.post('/api/users/kesepain/tasks/crons', async ({ request }) => {
      captured = await request.json() as Record<string, unknown>
      return HttpResponse.json({ created: true })
    }))
    renderPage('/tasks')
    fireEvent.click(await screen.findByRole('button', { name: '创建定时任务' }))
    const dialog = screen.getByRole('dialog', { name: '创建定时任务' })
    fireEvent.input(within(dialog).getByRole('textbox', { name: '任务名称' }), { target: { value: '单次' } })
    fireEvent.input(within(dialog).getByRole('textbox', { name: '执行内容' }), { target: { value: '测试' } })
    fireEvent.click(within(dialog).getByRole('button', { name: '单次' }))
    fireEvent.input(dialog.querySelector('input[type="datetime-local"]')!, { target: { value: '2030-01-01T09:15' } })
    fireEvent.click(within(dialog).getByRole('button', { name: '创建任务' }))
    await waitFor(() => expect(captured?.next_run_at).toBe('2030-01-01T09:15:00+08:00'))
    expect(captured).toMatchObject({ title: '单次', prompt: '测试', type: 'once', status: 'enabled' })
  })

  it('编辑多时刻任务保存实际修改的时刻并保留现有状态', async () => {
    let captured: Record<string, unknown> | undefined
    const task = { task_id: 'cron_edit', title: '多时刻', prompt: '测试', user_defined: true,
      type: 'daily', status: 'completed', times: ['09:00', '20:00'] } satisfies Partial<CronTaskSummary>
    server.use(
      http.get('/api/users/kesepain/tasks', () => HttpResponse.json(tasksSnapshot(task))),
      http.get('/api/users/kesepain/tasks/crons/cron_edit', () => HttpResponse.json({ cron_task: task })),
      http.put('/api/users/kesepain/tasks/crons/cron_edit', async ({ request }) => {
        captured = await request.json() as Record<string, unknown>
        return HttpResponse.json({ updated: true })
      }),
    )
    renderPage('/tasks?tab=cron')
    fireEvent.click(await screen.findByRole('button', { name: '编辑' }))
    const dialog = await screen.findByRole('dialog', { name: '编辑定时任务' })
    const clocks = dialog.querySelectorAll('input[type="time"]')
    expect(clocks).toHaveLength(2)
    fireEvent.input(clocks[0], { target: { value: '21:30' } })
    fireEvent.click(within(dialog).getByRole('button', { name: '保存修改' }))
    await waitFor(() => expect(captured?.times).toEqual(['20:00', '21:30']))
    expect(captured).not.toHaveProperty('status')
    expect(captured).not.toHaveProperty('time')
  })

  it('定时任务编辑期间列表连续轮询，保存失败留稿，重新保存不会重复提交或改写排期', async () => {
    const task = { task_id: 'cron_edit', title: '一次性原标题', prompt: '原执行内容', user_defined: true,
      type: 'once', status: 'paused', next_run_at: '2030-01-01T01:15:30Z', timeout: 120 } satisfies Partial<CronTaskSummary>
    let title = task.title
    let release!: () => void
    const held = new Promise<void>(resolve => { release = resolve })
    const writes: Array<Record<string, unknown>> = []
    server.use(
      http.get('/api/users/kesepain/tasks', () => HttpResponse.json(tasksSnapshot({ ...task, title }, 'kesepain', 1))),
      http.get('/api/users/kesepain/tasks/crons/cron_edit', () => HttpResponse.json({ cron_task: task })),
      http.put('/api/users/kesepain/tasks/crons/cron_edit', async ({ request }) => {
        writes.push(await request.json() as Record<string, unknown>)
        if (writes.length === 1) {
          await held
          return HttpResponse.json({ error: { message: '任务正在执行，请稍后再保存' } }, { status: 409 })
        }
        title = String(writes.at(-1)?.title)
        return HttpResponse.json({ updated: true })
      }),
    )
    renderPage('/tasks?tab=cron')
    fireEvent.click(await screen.findByRole('button', { name: '编辑' }))
    const dialog = await screen.findByRole('dialog', { name: '编辑定时任务' })
    const heading = screen.getByRole('heading', { name: '任务中枢' })
    const form = within(dialog)
    const name = form.getByRole('textbox', { name: '任务名称' })
    const prompt = form.getByRole('textbox', { name: '执行内容' })
    const save = form.getByRole('button', { name: '保存修改' })
    try {
      expect(form.getByLabelText<HTMLInputElement>('执行时刻').value).toMatch(/^2030-01-01T09:15:30(?:\.000)?$/)
      expect(prompt).toHaveValue('原执行内容')
      name.focus()
      fireEvent.input(name, { target: { value: '未保存标题' } })
      fireEvent.input(prompt, { target: { value: '未保存执行内容' } })
      await waitFor(() => expect(name).toHaveFocus())
      for (const snapshot of ['同步快照一', '同步快照二']) {
        title = snapshot
        await waitFor(() => expect(document.querySelector('.entry-title')).toHaveTextContent(snapshot), { timeout: 2600 })
        expect(screen.getByRole('dialog', { name: '编辑定时任务' })).toBe(dialog)
        expect(screen.getByRole('heading', { name: '任务中枢' })).toBe(heading)
        expect(name).toHaveValue('未保存标题')
        expect(prompt).toHaveValue('未保存执行内容')
        expect(name).toHaveFocus()
      }

      fireEvent.input(form.getByRole('spinbutton', { name: '最大重试次数' }), { target: { value: '2' } })
      const cap = form.getByRole('spinbutton', { name: '最大重试间隔（秒）' })
      fireEvent.input(cap, { target: { value: '10' } })
      expect(save).toBeDisabled()
      fireEvent.input(cap, { target: { value: '900' } })
      fireEvent.input(form.getByRole('spinbutton', { name: '时限秒数' }), { target: { value: '0' } })
      expect(save).toBeDisabled()
      fireEvent.input(form.getByRole('spinbutton', { name: '时限秒数' }), { target: { value: '120' } })
      fireEvent.change(form.getByRole('combobox', { name: '单次执行时限' }), { target: { value: 'inherit' } })
      fireEvent.click(save)
      fireEvent.click(save)
      fireEvent.keyDown(dialog, { key: 'Escape' })
      expect(dialog).toBeInTheDocument()
      expect(save).toBeDisabled()
      await waitFor(() => expect(writes).toHaveLength(1))
      const expected = { title: '未保存标题', prompt: '未保存执行内容', type: 'once',
        retry_max_retries: 2, clear_timeout: true }
      expect(writes[0]).toEqual(expected)
      release()
      expect(await form.findByRole('alert')).toHaveTextContent('任务正在执行，请稍后再保存')
      expect(name).toHaveValue('未保存标题')
      expect(prompt).toHaveValue('未保存执行内容')
      fireEvent.click(save)
      await waitFor(() => expect(dialog).not.toBeInTheDocument())
      await waitFor(() => expect(document.querySelector('.entry-title')).toHaveTextContent('未保存标题'))
      expect(writes).toEqual([expected, expected])
    } finally { release() }
  }, 10_000)

  it('展示等待重试、按触发分组的尝试，并能取消等待', async () => {
    let captured: unknown
    let cancelled = false
    const endpoint = '/api/users/kesepain/tasks/crons/cron_retry'
    const task = {
      task_id: 'cron_retry', title: '重试测试', user_defined: true, status: 'retry_wait',
      type: 'daily', time: '09:00', next_run_at: '2026-12-11T09:00:00+08:00',
      latest_run_at: '2026-12-11T09:01:00+08:00', created_at: '2026-12-10T09:00:00+08:00',
      last_state: 'retry_wait', retry_max_retries: 2, retry_attempts: 0,
      retry_at: '2026-12-11T09:02:00+08:00', last_failure: { category: 'upstream_error', code: 'unavailable' },
    }
    const summary = () => cancelled ? {
      ...task, status: 'cancelled', last_state: 'cancelled', retry_at: '', next_run_at: '',
    } : task
    server.use(
      http.get('/api/users/kesepain/tasks', () => HttpResponse.json({
        user: 'kesepain', plans: [], executions: [], cron_tasks: [summary()],
        summary: { active_plans: 0, waiting_plans: 0, enabled_crons: cancelled ? 0 : 1, completed_plans: 0 },
      })),
      http.get(endpoint, () => HttpResponse.json({ cron_task: {
        ...summary(), prompt: '测试',
        occurrences: [{ occurrence_id: 'same-trigger', latest_at: task.latest_run_at, attempts: [{
          id: 'attempt-1', run_attempt: 1, status: 'retry_wait', attempt_status: 'failed',
          executed_at: task.latest_run_at, failure_category: 'upstream_error', next_retry_at: task.retry_at,
        }] }],
      } })),
      http.put(endpoint, async ({ request }) => {
        captured = await request.json()
        cancelled = true
        return HttpResponse.json({ updated: true, cancellation_requested: false, cron_task: summary() })
      }),
    )
    renderPage('/tasks?tab=cron')
    expect((await screen.findAllByText('等待重试')).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/第 1 次重试，预计 .*09:02 执行/).length).toBeGreaterThan(0)
    expect(await screen.findByText(/1 次执行/, { selector: 'summary' })).toBeVisible()
    expect(screen.getByText(/第 1 次执行/, { selector: 'li' })).toHaveTextContent('失败')
    fireEvent.click(screen.getByRole('button', { name: '取消定时任务' }))
    const confirm = await screen.findByRole('dialog', { name: '取消定时任务' })
    fireEvent.click(within(confirm).getByRole('button', { name: '取消定时任务' }))
    await waitFor(() => expect(screen.queryByRole('button', { name: '取消定时任务' })).not.toBeInTheDocument())
    expect(captured).toEqual({ status: 'cancelled' })
    expect(screen.getAllByText('已取消').length).toBeGreaterThan(0)
  })

  it('超时单次任务须重新选时间，可同时取消 Cron 时限', async () => {
    let captured: Record<string, unknown> | undefined
    const task = {
      task_id: 'cron_test', title: '隔离测试', user_defined: true, status: 'timed_out',
      type: 'once', timeout: 100, next_run_at: '', latest_run_at: '2026-12-09T09:00:00+08:00',
      created_at: '2026-12-08T09:00:00+08:00', last_state: 'timed_out', last_stop_reason: 'timeout', prompt: '测试',
    }
    server.use(
      http.get('/api/users/kesepain/tasks', () => HttpResponse.json({
        user: 'kesepain', plans: [], executions: [], cron_tasks: [task],
        summary: { active_plans: 0, waiting_plans: 0, enabled_crons: 0, completed_plans: 0 },
      })),
      http.get('/api/users/kesepain/tasks/crons/cron_test', () => HttpResponse.json({ cron_task: task })),
      http.put('/api/users/kesepain/tasks/crons/cron_test', async ({ request }) => {
        captured = await request.json() as Record<string, unknown>
        return HttpResponse.json({ updated: true })
      }),
    )
    renderPage('/tasks?tab=cron')
    await waitFor(() => {
      expect(screen.getByText('上次停止原因')).toBeVisible()
      expect(screen.getByText('执行超时', { selector: '.desc-val' })).toBeVisible()
    })
    fireEvent.click(await screen.findByRole('button', { name: '重新排期' }))
    const dialog = within(await screen.findByRole('dialog', { name: '重新排期' }))
    const save = dialog.getByRole('button', { name: '保存并启用' })
    const seconds = dialog.getByRole('spinbutton', { name: '时限秒数' })
    expect(save).toBeDisabled()
    expect(seconds).toHaveValue(100)
    fireEvent.input(dialog.getByLabelText('执行时刻'), { target: { value: '2000-01-01T09:15' } })
    expect(dialog.getByText('重新启用单次任务需要未来的执行时刻')).toBeVisible()
    expect(save).toBeDisabled()
    fireEvent.input(dialog.getByLabelText('执行时刻'), { target: { value: '2035-01-01T09:15' } })
    fireEvent.input(seconds, { target: { value: '86401' } })
    expect(dialog.getByText('执行时限必须是 1–86400 秒的整数')).toBeVisible()
    expect(save).toBeDisabled()
    fireEvent.change(dialog.getByRole('combobox', { name: '单次执行时限' }), { target: { value: 'unlimited' } })
    expect(dialog.queryByRole('spinbutton', { name: '时限秒数' })).toBeNull()
    expect(save).toBeEnabled()
    fireEvent.click(save)
    await waitFor(() => expect(captured).toEqual({
      title: task.title, type: 'once', prompt: task.prompt, status: 'enabled',
      next_run_at: '2035-01-01T09:15:00+08:00', no_timeout: true,
    }))
  })

  it('错误库存不伪装为空页面，可重试恢复', async () => {
    let fail = true
    server.use(http.get('/api/users/kesepain/agents', () => fail
      ? HttpResponse.json({ error: { message: '库存读取失败', code: 'unavailable' } }, { status: 503 })
      : HttpResponse.json({ user: 'kesepain', summary: { total: 0, enabled: 0, global: 0, user: 0 }, agents: [] })))
    renderPage('/agents')
    expect(await screen.findByRole('alert')).toHaveTextContent('库存读取失败')
    fail = false
    fireEvent.click(screen.getByRole('button', { name: '重试' }))
    expect(await screen.findByRole('heading', { name: '子智能体' })).toBeInTheDocument()
  })

  it('任务读取过滤系统 Cron 记录，并为旧记录补稳定选择键', async () => {
    server.use(http.get('/api/users/kesepain/tasks', () => HttpResponse.json({ user: 'kesepain',
      summary: { active_plans: 0, waiting_plans: 0, enabled_crons: 0, completed_plans: 0 },
      plans: [], cron_tasks: [], executions: [
        { kind: 'cron', user_defined: false, task_id: 'maintenance', title: '系统维护', updated_at: '2026-10-10' },
        { kind: 'cron', user_defined: true, task_id: 'daily', title: '用户任务', updated_at: '2026-10-10' },
      ],
    })))
    const data = await loadReferenceData('/tasks', 'kesepain', 's1')
    expect(data.tasks.executions).toHaveLength(1)
    expect(data.tasks.executions[0].record_id).toContain('daily')
  })

  it('任务独立可调分页，选中定时任务后读取实际 prompt', async () => {
    server.use(
      http.get('/api/users/kesepain/tasks', () => HttpResponse.json({ user: 'kesepain',
        summary: { active_plans: 0, waiting_plans: 0, enabled_crons: 30, completed_plans: 0 },
        plans: [], executions: [], cron_tasks: Array.from({ length: 30 }, (_, i) => ({
          task_id: `cron-${i}`, title: `调度-${i}`, user_defined: true, type: 'daily', time: '18:00', status: 'enabled',
          next_run_at: `2026-10-${String(1 + i).padStart(2, '0')}T18:00:00+08:00`, latest_run_at: '', created_at: '', last_state: i === 29 ? 'failed' : 'never',
        })),
      })),
      http.get('/api/users/kesepain/tasks/crons/:taskId', ({ params }) => HttpResponse.json({
        cron_task: { task_id: params.taskId, title: '实际调度', user_defined: true, type: 'daily', status: 'enabled', prompt: '真实任务正文' },
      })),
    )
    renderPage('/tasks?tab=cron')
    await screen.findByText('共 30 条 · 每页 20 条')
    expect(await screen.findByText('真实任务正文')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /调度-29/ })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '下一页' }))
    expect(screen.getByRole('button', { name: /调度-29/ })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('checkbox', { name: '失败优先' }))
    expect(screen.getAllByRole('button', { name: /调度-/ })[0]).toHaveTextContent('调度-29')
    fireEvent.change(screen.getByLabelText('每页条数'), { target: { value: '50' } })
    expect(screen.getAllByRole('button', { name: /调度-/ })).toHaveLength(30)
    expect(screen.queryByRole('button', { name: '下一页' })).not.toBeInTheDocument()
  })

  it('定时创建检查必填字段并提交分钟精度时间', async () => {
    let captured: Record<string, unknown> | undefined
    server.use(http.post('/api/users/kesepain/tasks/crons', async ({ request }) => {
      captured = await request.json() as Record<string, unknown>
      return HttpResponse.json({ created: true })
    }))
    renderPage('/tasks')
    fireEvent.click(await screen.findByRole('button', { name: '创建定时任务' }))
    const dialog = document.querySelector('.modal') as HTMLElement
    expect(within(dialog).getByRole('button', { name: '创建任务' })).toBeDisabled()
    fireEvent.input(dialog.querySelector('input')!, { target: { value: '网页测试调度' } })
    expect(within(dialog).getByRole('button', { name: '创建任务' })).toBeDisabled()
    expect(captured).toBeUndefined()
    fireEvent.input(within(dialog).getByRole('textbox', { name: '执行内容' }), { target: { value: '汇总测试日志' } })
    expect(within(dialog).getByRole('button', { name: '创建任务' })).toBeEnabled()
    fireEvent.click(within(dialog).getByRole('button', { name: '创建任务' }))
    await waitFor(() => expect(captured?.title).toBe('网页测试调度'))
    expect(captured?.type).toBe('daily')
    expect(captured?.time).toBe('03:30')
    expect(captured?.prompt).toBe('汇总测试日志')
    expect(captured?.status).toBe('enabled')
  })

  it.each([
    ['once', '单次'],
    ['weekly', '每周'],
    ['monthly', '每月'],
    ['recurring', '周期'],
  ])('%s 调度类型提交相应字段，切换类型后重新校验', async (type, label) => {
    let captured: Record<string, unknown> | undefined
    server.use(http.post('/api/users/kesepain/tasks/crons', async ({ request }) => {
      captured = await request.json() as Record<string, unknown>
      return HttpResponse.json({ created: true })
    }))
    renderPage('/tasks')
    fireEvent.click(await screen.findByRole('button', { name: '创建定时任务' }))
    const dialog = screen.getByRole('dialog', { name: '创建定时任务' })
    fireEvent.input(within(dialog).getByRole('textbox', { name: '任务名称' }), { target: { value: '调度测试' } })
    fireEvent.input(within(dialog).getByRole('textbox', { name: '执行内容' }), { target: { value: '本地测试' } })
    fireEvent.click(within(dialog).getByRole('button', { name: label }))
    const submit = within(dialog).getByRole('button', { name: '创建任务' })
    if (type === 'once') {
      expect(submit).toBeDisabled()
      fireEvent.input(dialog.querySelector('input[type="datetime-local"]')!, { target: { value: '2030-01-01T09:15:30' } })
    } else if (type === 'weekly') {
      expect(submit).toBeDisabled()
      fireEvent.click(within(dialog).getByRole('button', { name: '周一' }))
    } else if (type === 'monthly') {
      expect(submit).toBeDisabled()
      fireEvent.click(within(dialog).getByRole('button', { name: '15' }))
    }
    expect(submit).toBeEnabled()
    fireEvent.click(submit)
    await waitFor(() => expect(captured?.type).toBe(type))
    if (type === 'once') {
      expect(captured?.next_run_at).toBe('2030-01-01T09:15:30+08:00')
      expect(captured).not.toHaveProperty('time')
      expect(captured).not.toHaveProperty('max_runs')
    } else if (type === 'recurring') {
      expect(captured?.interval_seconds).toBe(3600)
      expect(captured).not.toHaveProperty('time')
    } else {
      expect(captured?.time).toBe('03:30')
      if (type === 'weekly') expect(captured?.weekdays).toEqual([1])
      if (type === 'monthly') expect(captured?.month_days).toEqual([15])
    }
  })

  it('开关写请求失败回滚显示并提供真实错误', async () => {
    server.use(http.patch('/api/users/kesepain/skills/builtin/enabled', () =>
      HttpResponse.json({ error: { message: '不允许禁用', code: 'conflict' } }, { status: 409 })))
    renderPage('/skills')
    const toggle = (await screen.findAllByRole('switch'))[0]
    expect(toggle).toHaveAttribute('aria-checked', 'true')
    fireEvent.click(toggle)
    await screen.findByText('不允许禁用')
    await waitFor(() => expect(toggle).toHaveAttribute('aria-checked', 'true'))
  })

  it('知识页内跳转会选中目标文档，不会静默丢弃未保存的草稿', async () => {
    vi.stubGlobal('Blob', NodeBlob)
    server.use(http.get('/api/users/kesepain/knowledge/user/preview', () => HttpResponse.text('[共享资料](/knowledge/share/team.md)')),
      http.get('/api/users/kesepain/knowledge/shared/preview', () => HttpResponse.text('# 共享正文')))
    renderPage('/knowledge')
    fireEvent.click(await screen.findByRole('treeitem', { name: '用户' }))
    fireEvent.click(await screen.findByRole('treeitem', { name: 'notes.md' }))
    fireEvent.click(await screen.findByRole('link', { name: '共享资料' }))
    await screen.findByText('共享正文')
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    fireEvent.input(await screen.findByRole('textbox', { name: '知识文件内容' }), { target: { value: '[返回笔记](/users/kesepain/knowledge/notes.md)' } })
    fireEvent.click(screen.getByRole('button', { name: '预览' }))
    fireEvent.click(await screen.findByRole('link', { name: '返回笔记' }))
    await screen.findByText('放弃未保存的修改？')
    expect(screen.getByText('有未保存修改')).toBeVisible()
  })

  it('知识正文按需 GET，修改通过 PUT 保存当前用户与路径', async () => {
    vi.stubGlobal('Blob', NodeBlob)
    let saved: unknown
    server.use(http.put('/api/users/kesepain/knowledge/user/document', async ({ request }) => {
      expect(new URL(request.url).searchParams.get('path')).toBe('notes.md')
      saved = await request.json()
      return HttpResponse.json({ content: '# 已更新', size: 10 })
    }))
    renderPage('/knowledge')
    fireEvent.click(await screen.findByRole('treeitem', { name: '用户' }))
    fireEvent.click(await screen.findByRole('treeitem', { name: 'notes.md' }))
    await screen.findByText('知识正文')
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    const editor = await screen.findByRole('textbox', { name: '知识文件内容' })
    fireEvent.input(editor, { target: { value: '# 已更新' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(saved).toEqual({ content: '# 已更新' }))
  })

  it('诊断消费真实百分比、数字趋势、组件 state/health 字段', async () => {
    renderPage('/status?tab=tokens')
    expect(await screen.findByRole('slider', { name: '24 小时趋势' })).toBeInTheDocument()
    expect(screen.getByRole('img', { name: /Token 总量趋势/ })).toBeInTheDocument()
    expect(document.body.textContent).not.toMatch(/NaN|\[object Object\]/)
    fireEvent.click(screen.getByRole('button', { name: /外部组件/ }))
    expect(await screen.findByText('最近更新偏慢')).toBeInTheDocument()
    expect(document.body.textContent).not.toContain('undefined')
  })

  it('刷新保留当前诊断标签，不跳回诊断首页', async () => {
    const client = renderPage('/status')
    await screen.findByRole('heading', { name: '运行诊断' })
    fireEvent.click(screen.getByRole('button', { name: /外部组件/ }))
    await screen.findByText('最近更新偏慢')
    await act(() => client.invalidateQueries({ queryKey: ['runtime-status', 'kesepain', 's1'] }))
    expect(screen.getByText('最近更新偏慢')).toBeInTheDocument()
  })

  it('文件使用后端列表，删除必须确认，取消不发 DELETE', async () => {
    let deletes = 0
    server.use(http.delete('/api/users/kesepain/files/:scope', () => {
      deletes++
      return HttpResponse.json({ deleted: [] })
    }))
    renderPage('/files', true)
    fireEvent.click(await screen.findByRole('checkbox', { name: '选择 readme.txt' }))
    fireEvent.click(screen.getByRole('button', { name: /删除选中/ }))
    expect(screen.getByRole('alertdialog')).toBeInTheDocument()
    expect(deletes).toBe(0)
    fireEvent.click(screen.getByRole('button', { name: '取消' }))
    expect(deletes).toBe(0)
  })
})
