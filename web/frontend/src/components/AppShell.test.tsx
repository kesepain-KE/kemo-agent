import { cardHistory } from '../test/cardHistory'
import * as clipboard from '../utils/clipboard'
import { InfiniteQueryObserver, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { delay, http, HttpResponse } from 'msw'
import { MemoryRouter, Route, Routes, useLocation, useNavigate, useOutletContext } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AppShell, injectionPolicyPresentation, persistLastActiveUser, readLastActiveUser, resolveCurrentUser } from './AppShell'
import { ChatPage } from '../pages/ChatPage'
import { SettingsPage } from '../pages/SettingsPage'
import { server } from '../test/server'
import { chatDraftKey, useChatDraftStore } from '../store/chatDrafts'
import { useCompressionStatus } from '../store/compressionStatus'
import { useScratchSender } from '../store/scratchNotes'
import { openWorkspaceSummary, useWorkspaceStore } from '../store/workspace'
import type { OverviewResponse, SessionSummary } from '../types/api'
import { forgetSession, readRememberedSession, rememberSession } from '../sessionNavigation'
import type { ShellOutletContext } from './appShellTypes'

const assistantText = (text: string) => (_: string, element: Element | null) =>
  element?.classList.contains('markdown-body') === true && element.textContent === text
const reasoningText = (text: string) => (_: string, element: Element | null) =>
  element?.matches('.trace-body pre') === true && element.textContent === text

afterEach(() => {
  useScratchSender.setState({ handlers: {} })
  useChatDraftStore.getState().clearAll()
  useCompressionStatus.setState({ entries: {} })
  useWorkspaceStore.setState({ users: {} })
  localStorage.removeItem('kemo-last-active-user')
  localStorage.removeItem('kemo-layout:kesepain')
  forgetSession('kesepain')
  forgetSession('reviewer')
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

it('scratchpad sends through the existing chat endpoint without clearing the composer', async () => {
  const interceptedFetch = globalThis.fetch.bind(globalThis)
  const requests: Array<{ prompt: string; session_id: string }> = []
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
    if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
    requests.push(JSON.parse(String(init?.body)))
    return new Response('event: done\ndata: {"type":"done","metadata":{"committed":true,"status":"completed"}}\n\n',
      { headers: { 'Content-Type': 'text/event-stream' } })
  }))
  renderApp('/chat?user=kesepain&session=s1')
  const composer = await screen.findByRole('textbox', { name: '消息内容' })
  fireEvent.change(composer, { target: { value: 'keep composer text' } })
  let accepted = false
  await act(async () => {
    accepted = await useScratchSender.getState().handlers[chatDraftKey('kesepain', 's1')]('scratch submission')
  })
  expect(accepted).toBe(true)
  expect(requests).toHaveLength(1)
  expect(requests[0]).toMatchObject({ prompt: 'scratch submission', session_id: 's1' })
  expect(composer).toHaveValue('keep composer text')
})

it('scratchpad queues while running and the later queued send preserves newly typed composer text', async () => {
  const interceptedFetch = globalThis.fetch.bind(globalThis)
  const prompts: string[] = []
  let controller: ReadableStreamDefaultController<Uint8Array> | undefined
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
    if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
    prompts.push(JSON.parse(String(init?.body)).prompt)
    const done = 'event: done\ndata: {"type":"done","metadata":{"committed":true,"status":"completed"}}\n\n'
    return new Response(prompts.length === 1 ? new ReadableStream({
      start(value) { controller = value },
    }) : done, { headers: { 'Content-Type': 'text/event-stream' } })
  }))
  renderApp('/chat?user=kesepain&session=s1')
  const composer = await screen.findByRole('textbox', { name: '消息内容' })
  fireEvent.change(composer, { target: { value: 'first run' } })
  fireEvent.click(screen.getByRole('button', { name: '发送' }))
  await waitFor(() => expect(prompts).toHaveLength(1))
  try {
    await act(async () => {
      expect(await useScratchSender.getState().handlers[chatDraftKey('kesepain', 's1')]('queued scratch')).toBe(true)
    })
    fireEvent.change(composer, { target: { value: 'new composer text' } })
  } finally {
    controller?.enqueue(new TextEncoder().encode('event: done\ndata: {"type":"done","metadata":{"committed":true,"status":"completed"}}\n\n'))
    controller?.close()
  }
  await waitFor(() => expect(prompts).toEqual(['first run', 'queued scratch']))
  expect(composer).toHaveValue('new composer text')
})

describe('AppShell user persistence', () => {
  it('pagehide releases only this document; hidden visibility cannot revive it and pageshow resumes in order', async () => {
    const transitions: Array<{ release: boolean; client_id: string; lease_sequence: number }> = []
    server.use(http.post('/api/users/kesepain/sessions/s1/lease*', async ({ request }) => {
      const body = await request.json() as { client_id: string; lease_sequence: number }
      transitions.push({ release: new URL(request.url).pathname.endsWith('/release'), ...body })
      return HttpResponse.json({ leased: true })
    }))
    renderApp('/chat?user=kesepain&session=s1')
    await waitFor(() => expect(transitions).toHaveLength(1))
    fireEvent(window, new Event('pagehide'))
    await waitFor(() => expect(transitions).toHaveLength(2))
    fireEvent(document, new Event('visibilitychange'))
    await act(async () => { await delay(50) })
    expect(transitions).toHaveLength(2)
    fireEvent(window, new Event('pageshow'))
    await waitFor(() => expect(transitions).toHaveLength(3))
    expect(transitions.map(item => item.release)).toEqual([false, true, false])
    expect(new Set(transitions.map(item => item.client_id)).size).toBe(1)
    expect(transitions[1].lease_sequence).toBeGreaterThan(transitions[0].lease_sequence)
    expect(transitions[2].lease_sequence).toBeGreaterThan(transitions[1].lease_sequence)
  })

  it('retains the document lease on a persisted BFCache pagehide', async () => {
    const lease = '/api/users/kesepain/sessions/s1/lease'
    const fetches = vi.spyOn(globalThis, 'fetch')
    const requests = () => fetches.mock.calls
      .map(([input]) => new URL(input instanceof Request ? input.url : String(input), window.location.origin).pathname)
      .filter(path => path === lease || path === `${lease}/release`)
    renderApp('/chat?user=kesepain&session=s1')
    await waitFor(() => expect(requests()).toEqual([lease]))
    await act(async () => {
      fireEvent(window, new PageTransitionEvent('pagehide', { persisted: true }))
    })
    expect(requests()).not.toContain(`${lease}/release`)
  })

  it.each([false, true])('keeps the original archive and draft until explicit reopen (sibling won: %s)', async (siblingWon) => {
    rememberSession('kesepain', 'archived')
    const key = chatDraftKey('kesepain', 'archived')
    useChatDraftStore.getState().setText(key, '原会话草稿')
    let closed = true
    const restore = vi.fn(() => HttpResponse.json({ session: { session_id: 'replacement' } }))
    const reopen = vi.fn(() => {
      closed = false
      if (siblingWon) return HttpResponse.json({ error: { code: 'conflict', message: 'another tab reopened' } }, { status: 409 })
      return HttpResponse.json({ reopened: true })
    })
    const touches: string[] = []
    server.use(
      http.get('/api/users/kesepain/sessions/active', restore),
      http.post('/api/users/kesepain/sessions/archived/reopen', reopen),
      http.post('/api/users/kesepain/sessions/archived/lease', () => {
        touches.push(closed ? 'closed' : 'open')
        return closed ? HttpResponse.json({ error: { code: 'session_closed', message: 'closed' } }, { status: 404 })
          : HttpResponse.json({ leased: true })
      }),
      http.get('/api/users/kesepain/sessions/archived/history', () => HttpResponse.json({
        ...cardHistory({
          user: 'kesepain', source: 'web', session_id: 'archived',
          messages: [{ role: 'user', content: '已归档的原会话正文' }], integrations: [], integration_traces: [],
        }),
        state: closed ? 'closed' : 'open',
      })),
    )
    const app = renderApp('/chat?user=kesepain')
    const resume = await screen.findByRole('button', { name: '继续此对话' }, { timeout: 10000 })
    expect(screen.getByText('已归档的原会话正文')).toBeInTheDocument()
    const input = screen.getByRole('textbox', { name: '消息内容' })
    expect(input).toHaveValue('原会话草稿')
    expect(input).toBeDisabled()
    expect(app.getSearch()).toBe('?user=kesepain&session=archived')
    expect(readRememberedSession('kesepain')).toBe('archived')
    expect(reopen).not.toHaveBeenCalled()
    expect(restore).not.toHaveBeenCalled()

    fireEvent.click(resume)
    await waitFor(() => expect(input).toBeEnabled())
    expect(reopen).toHaveBeenCalledOnce()
    expect(touches).toEqual(['closed', 'open'])
    expect(input).toHaveValue('原会话草稿')
    expect(app.getSearch()).toBe('?user=kesepain&session=archived')
    expect(screen.queryByRole('button', { name: '继续此对话' })).not.toBeInTheDocument()
  })

  it.each([401, 503])('keeps the original URL, draft and pointer when history verification returns %s', async (status) => {
    rememberSession('kesepain', 'uncertain')
    useChatDraftStore.getState().setText(chatDraftKey('kesepain', 'uncertain'), '待保留的草稿')
    const restore = vi.fn(() => HttpResponse.json({ session: { session_id: 'replacement' } }))
    server.use(
      http.get('/api/users/kesepain/sessions/active', restore),
      http.post('/api/users/kesepain/sessions/uncertain/lease', () =>
        HttpResponse.json({ error: { code: 'not_found', message: 'unknown' } }, { status: 404 })),
      http.get('/api/users/kesepain/sessions/uncertain/history', () =>
        HttpResponse.json({ error: { message: 'unavailable' } }, { status })),
    )
    const app = renderApp('/chat?user=kesepain&session=uncertain')
    await screen.findByRole('button', { name: '重新检查' })
    expect(app.getSearch()).toBe('?user=kesepain&session=uncertain')
    expect(readRememberedSession('kesepain')).toBe('uncertain')
    expect(screen.getByRole('textbox', { name: '消息内容' })).toHaveValue('待保留的草稿')
    expect(screen.queryByRole('button', { name: '继续此对话' })).not.toBeInTheDocument()
    expect(restore).not.toHaveBeenCalled()
  })

  it('shows a durable pending receipt without a local Run journal or a new submission', async () => {
    const submit = vi.fn(() => HttpResponse.error())
    server.use(
      http.get('/api/users/kesepain/sessions/s1/run', () =>
        HttpResponse.json({ run: null, execution: { status: 'result_pending' } })),
      http.post('/api/chat', submit),
    )
    const app = renderApp('/chat?user=kesepain&session=s1')
    expect(await screen.findByText('后台执行结果待提交。')).toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: '消息内容' })).toBeDisabled()
    expect(app.getSearch()).toBe('?user=kesepain&session=s1')
    expect(submit).not.toHaveBeenCalled()
  })

  it('loads history and current execution for the URL session when the new document was discarded', async () => {
    const property = Object.getOwnPropertyDescriptor(document, 'wasDiscarded')
    Object.defineProperty(document, 'wasDiscarded', { configurable: true, value: true })
    rememberSession('kesepain', 'another-session')
    const lease = vi.fn(() => HttpResponse.json({ leased: true }))
    const restore = vi.fn(() => HttpResponse.error())
    const submit = vi.fn(() => HttpResponse.error())
    server.use(
      http.get('/api/users/kesepain/sessions/active', restore),
      http.post('/api/users/kesepain/sessions/s1/lease', lease),
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [{ role: 'user', content: '丢弃前已保存的正文' }], integrations: [], integration_traces: [],
      }))),
      http.get('/api/users/kesepain/sessions/s1/run', () =>
        HttpResponse.json({ run: null, execution: { status: 'active' } })),
      http.post('/api/chat', submit),
    )
    try {
      const app = renderApp('/chat?user=kesepain&session=s1')
      expect(await screen.findByText('丢弃前已保存的正文')).toBeInTheDocument()
      expect(await screen.findByText('此对话仍在后台执行。')).toBeInTheDocument()
      expect(app.getSearch()).toBe('?user=kesepain&session=s1')
      expect(lease).toHaveBeenCalledOnce()
      expect(restore).not.toHaveBeenCalled()
      expect(submit).not.toHaveBeenCalled()
    } finally {
      if (property) Object.defineProperty(document, 'wasDiscarded', property)
      else Reflect.deleteProperty(document, 'wasDiscarded')
    }
  })

  it('后端重启后从无参数页面恢复最近访问空间，即使它不在历史列表第一页', async () => {
    rememberSession('kesepain', 'selected-old')
    let restores = 0
    server.use(
      http.get('/api/users/kesepain/sessions/active', () => {
        restores += 1
        return HttpResponse.json({ session: { session_id: 'background-latest' } })
      }),
      http.get('/api/users/kesepain/sessions/selected-old/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', session_id: 'selected-old',
        messages: [{ role: 'user', content: '最近访问空间的正文' }], integrations: [], integration_traces: [],
      }))),
    )
    const app = renderApp('/chat?user=kesepain')
    await waitFor(() => expect(app.getSearch()).toBe('?user=kesepain&session=selected-old'))
    expect(await screen.findByText('最近访问空间的正文')).toBeInTheDocument()
    expect(restores).toBe(0)
  })

  it('URL 显式空间优先于缓存，并在切页后保留原空间和草稿', async () => {
    rememberSession('kesepain', 'cached-other')
    const app = renderApp('/chat?user=kesepain&session=s1')
    fireEvent.change(await screen.findByRole('textbox', { name: '消息内容' }), { target: { value: '保留在原空间' } })
    fireEvent.click(screen.getByRole('link', { name: '配置' }))
    await screen.findByRole('heading', { name: '配置' })
    expect(app.getSearch()).toBe('?user=kesepain&session=s1')
    fireEvent.click(screen.getByRole('link', { name: '对话' }))
    expect(await screen.findByRole('textbox', { name: '消息内容' })).toHaveValue('保留在原空间')
    expect(app.getSearch()).toBe('?user=kesepain&session=s1')
  })

  it('新建此用户标签页保留原页面，并通过安全新标签链接请求独立对话', async () => {
    const app = renderApp('/chat?user=kesepain&session=s1')
    fireEvent.click(await screen.findByRole('button', { name: '切换当前用户' }))
    const link = screen.getByRole('menuitem', { name: '新建此用户标签页' })
    expect(link).toHaveAttribute('href', '/chat?user=kesepain&new_session=1')
    expect(link).toHaveAttribute('target', '_blank')
    expect(link).toHaveAttribute('rel', 'noopener noreferrer')
    expect(app.getSearch()).toBe('?user=kesepain&session=s1')
  })

  it('新标签页只创建独立对话，不恢复用户已有会话，成功后清除创建标记', async () => {
    let creates = 0
    let restores = 0
    server.use(
      http.post('/api/users/kesepain/sessions', async () => {
        creates += 1
        await delay(30)
        return HttpResponse.json({ user: 'kesepain', created: true, session: { session_id: 'fresh_tab', integration_count: 0 } })
      }),
      http.get('/api/users/kesepain/sessions/active', () => {
        restores += 1
        return HttpResponse.json({ user: 'kesepain', session: { session_id: 's1', integration_count: 2 } })
      }),
    )
    const app = renderApp('/chat?user=kesepain&new_session=1')
    expect(screen.queryByRole('textbox', { name: '消息内容' })).not.toBeInTheDocument()
    await waitFor(() => expect(app.getSearch()).toBe('?user=kesepain&session=fresh_tab'))
    expect(creates).toBe(1)
    expect(restores).toBe(0)
  })

  it('新标签创建失败不自动重试或退回旧对话，提供显式重试', async () => {
    let creates = 0
    server.use(http.post('/api/users/kesepain/sessions', () => {
      creates += 1
      return creates === 1
        ? HttpResponse.json({ error: { message: 'test' } }, { status: 500 })
        : HttpResponse.json({ user: 'kesepain', created: true, session: { session_id: 'retry_tab', integration_count: 0 } })
    }))
    const app = renderApp('/chat?user=kesepain&new_session=1')
    fireEvent.click(await screen.findByRole('button', { name: '重试创建对话' }))
    await waitFor(() => expect(app.getSearch()).toBe('?user=kesepain&session=retry_tab'))
    expect(creates).toBe(2)
  })

  it('已清理对话恢复时解除绑定、刷新日期归档且不在开始页显示孤立计划', async () => {
    let creates = 0
    server.use(
      http.post('/api/users/kesepain/sessions/gone/lease', () => HttpResponse.json({ error: { code: 'not_found', message: 'gone' } }, { status: 404 })),
      http.get('/api/users/kesepain/sessions/gone/history', () => HttpResponse.json({ error: { code: 'not_found', message: 'gone' } }, { status: 404 })),
      http.post('/api/users/kesepain/sessions', () => {
        creates += 1
        return HttpResponse.json({ user: 'kesepain', created: true, session: { session_id: 'must_not_create', integration_count: 0 } })
      }),
      http.get('/api/users/kesepain/overview', ({ request }) => {
        const selectedSession = new URL(request.url).searchParams.get('session_id') || ''
        return HttpResponse.json({
          user: 'kesepain', session_id: selectedSession,
          context: { usage: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, estimated: false }, limit: 120000, percent: 0, integration_count: 0, round_limit: 30 },
          provider: { type: 'kemo', base_url: 'http://127.0.0.1:8741/v1', model: 'test-model', reasoning_effort: 'medium', timeout: 120, stream: false, credential_source: 'environment', configured: true },
          counts: { sessions: 0, knowledge_documents: 0, enabled_tools: 0, enabled_agents: 0, active_tasks: 1 },
          context_window: {
            tokens: { total_tokens: 0, capacity_tokens: 120000, percent: 0, source: 'unavailable' },
            conversation: { foreground_rounds: 0, archived_rounds: 0, integration_count: 0, session_tool_calls: 0, total_tool_calls: 0 },
            tasks: { active_plans: 1, waiting_crons: 0 }, capabilities: { tools_enabled: 0, tools_disabled: 0, agents_enabled: 0 },
            knowledge: { enabled: 0, disabled: 0 }, messages: { connected: 0 }, integrations: { expands: 0, senses: 0 },
          },
          runtime_host: { state: 'unmanaged', components: {} }, activities: [],
          active_plan: {
            plan_id: 'orphan-plan', title: '不应出现在开始页的孤立计划', description: '来源会话已经清理',
            status: 'paused', source: 'web', session_id: 'gone', revision: 1,
            progress: { completed: 1, total: 2, percent: 50 }, steps: [], updated_at: '2026-08-25T12:00:00+08:00',
          },
        })
      }),
    )
    const app = renderApp('/chat?user=kesepain&session=gone')
    app.client.setQueryData(['history-sessions', 'kesepain', '2026-08-25'], {
      user: 'kesepain', source: 'all', date: '2026-08-25', sessions: [{ session_id: 'gone' }],
    })
    await screen.findByText(/此对话已被清理或删除/)
    expect(screen.getByRole('button', { name: '查看历史' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '新建会话' })).toBeInTheDocument()
    await waitFor(() => expect(new URLSearchParams(app.getSearch()).has('session')).toBe(false))
    await waitFor(() => expect(app.client.getQueryState(['history-sessions', 'kesepain', '2026-08-25'])?.isInvalidated).toBe(true))
    await delay(30)
    expect(creates).toBe(0)
    expect(screen.queryByText('不应出现在开始页的孤立计划')).not.toBeInTheDocument()
    const modelButton = screen.getByTitle('模型与思考档位')
    expect(modelButton).toHaveTextContent('未读取模型')
    expect(modelButton.querySelector('.dot-warning')).toBeNull()
    fireEvent.click(modelButton)
    const dialog = screen.getByRole('dialog', { name: '模型与上下文' })
    expect(dialog).toHaveTextContent('未读取模型')
    expect(dialog).not.toHaveTextContent(/未配置|读取能力中/)
  })

  it('把注入策略状态码稳定映射为三个只读状态', () => {
    expect(injectionPolicyPresentation('dynamic').label).toBe('动态注入')
    expect(injectionPolicyPresentation('disabled').label).toBe('不注入')
  })

  it('URL 用户优先于浏览器中保存的上次用户', () => {
    expect(resolveCurrentUser('alice', 'bob', [{ name: 'alice' }, { name: 'bob' }])).toBe('alice')
  })

  it('没有 URL 用户时恢复浏览器上次选择的有效用户', () => {
    expect(resolveCurrentUser('', 'bob', [{ name: 'alice' }, { name: 'bob' }, { name: 'carol' }])).toBe('bob')
  })

  it('上次用户已删除时回退到当前用户列表第一项', () => {
    expect(resolveCurrentUser('', 'removed', [{ name: 'alice' }, { name: 'bob' }])).toBe('alice')
  })

  it('浏览器缓存只保存最近用户名', () => {
    persistLastActiveUser(' bob ')
    expect(readLastActiveUser()).toBe('bob')
    expect(localStorage.getItem('kemo-last-active-user')).toBe('bob')
  })
})

describe('Windows run sound', () => {
  it.each(['completed', 'limited'])('%s 重复收到 done 也只播放一次完成音效', async (status) => {
    vi.spyOn(window.navigator, 'userAgent', 'get').mockReturnValue('Mozilla/5.0 (Windows NT 10.0; Win64; x64)')
    const play = vi.fn().mockResolvedValue(undefined)
    const AudioMock = vi.fn(function AudioMock(this: { play: typeof play }, _url: string) {
      this.play = play
    })
    vi.stubGlobal('Audio', AudioMock)
    let chatRequests = 0
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      chatRequests += 1
      return new Response(
        ('event: done\ndata: ' + JSON.stringify({ type: 'done', metadata: { committed: true, status } }) + '\n\n').repeat(2),
        { headers: { 'Content-Type': 'text/event-stream' } },
      )
    }))
    server.use(
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [{ role: 'user', content: '音效测试已就绪' }], integrations: [], integration_traces: [],
      }))),
    )

    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('音效测试已就绪')
    const input = await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(input, { target: { value: '完成后播放音效' } })
    await waitFor(() => expect(screen.getByRole('button', { name: '发送' })).toBeEnabled())
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    await waitFor(() => expect(chatRequests).toBe(1))
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument())
    await waitFor(() => expect(AudioMock).toHaveBeenCalledOnce())
    expect(String(AudioMock.mock.calls[0][0])).toContain('/api/users/kesepain/completion-sound')
    expect(String(AudioMock.mock.calls[0][0])).not.toContain('?v=')
    expect(play).toHaveBeenCalledOnce()
  })

  it.each(['failed', 'partial', 'reconnected partial'])('%s 终态显示错误、恢复草稿，只播放失败音效一次', async (mode) => {
    vi.spyOn(window.navigator, 'userAgent', 'get').mockReturnValue('Mozilla/5.0 (Windows NT 10.0; Win64; x64)')
    const play = vi.fn().mockResolvedValue(undefined)
    const AudioMock = vi.fn(function AudioMock(this: { play: typeof play }, _url: string) {
      this.play = play
    })
    vi.stubGlobal('Audio', AudioMock)
    const partial = mode !== 'failed'
    const reconnect = mode === 'reconnected partial'
    const message = partial ? '模型未返回有效的最终答复' : '智能体运行失败'
    const terminal = {
      type: 'done',
      ...(partial ? { error: { code: 'missing_final_answer', message } } : {}),
      metadata: partial
        ? { committed: true, status: 'partial', stop_reason: 'missing_final_answer' }
        : { committed: false, status: 'failed' },
    }
    let chatRequests = 0
    let postedRunId = ''
    let recoveredRunId = ''
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      chatRequests += 1
      postedRunId = JSON.parse(String(init?.body)).run_id
      return new Response(
        reconnect
          ? 'event: reasoning_delta\ndata: {"type":"reasoning_delta","content":"处理中"}\n\n'
          : `event: done\ndata: ${JSON.stringify(terminal)}\n\n`,
        { headers: { 'Content-Type': 'text/event-stream' } },
      )
    }))
    server.use(
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [{ role: 'user', content: '失败音效测试已就绪' }], integrations: [], integration_traces: [],
      }))),
      http.get('/api/runs/:runId', ({ params }) => {
        recoveredRunId = String(params.runId)
        return HttpResponse.json({
          run_id: recoveredRunId, user: 'kesepain', source: 'web', session_id: 's1',
          cursor: 2, history_seq: 1, events: [], finished: true, stopping: false,
          snapshot_incomplete: false, terminal,
        })
      }),
    )

    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('失败音效测试已就绪')
    const input = await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(input, { target: { value: '触发失败音效' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    expect(await screen.findByText(`最终错误：${message}`)).toBeInTheDocument()
    await waitFor(() => expect(input).toHaveValue('触发失败音效'))
    expect(chatRequests).toBe(1)
    expect(postedRunId).not.toBe('')
    expect(recoveredRunId).toBe(reconnect ? postedRunId : '')
    await waitFor(() => expect(AudioMock).toHaveBeenCalledOnce())
    expect(String(AudioMock.mock.calls[0][0])).toContain('/api/users/kesepain/failure-sound')
    expect(String(AudioMock.mock.calls[0][0])).not.toContain('/completion-sound')
    expect(play).toHaveBeenCalledOnce()
  })

  it('用户取消运行不播放音效', async () => {
    vi.spyOn(window.navigator, 'userAgent', 'get').mockReturnValue('Mozilla/5.0 (Windows NT 10.0; Win64; x64)')
    const AudioMock = vi.fn()
    vi.stubGlobal('Audio', AudioMock)
    let chatRequests = 0
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      chatRequests += 1
      return new Response(
        'event: done\ndata: {"type":"done","metadata":{"committed":true,"status":"cancelled","cancelled":true}}\n\n',
        { headers: { 'Content-Type': 'text/event-stream' } },
      )
    }))
    server.use(
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [{ role: 'user', content: '取消测试已就绪' }], integrations: [], integration_traces: [],
      }))),
    )

    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('取消测试已就绪')
    const input = await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(input, { target: { value: '取消运行' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(chatRequests).toBe(1))
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument())
    expect(AudioMock).not.toHaveBeenCalled()
  })

  it('客户端流中断只显示未确认状态，不播放失败音效', async () => {
    vi.spyOn(window.navigator, 'userAgent', 'get').mockReturnValue('Mozilla/5.0 (Windows NT 10.0; Win64; x64)')
    const AudioMock = vi.fn()
    vi.stubGlobal('Audio', AudioMock)
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      return new Response(
        'event: text_delta\ndata: {"type":"text_delta","content":"partial"}\n\n',
        { headers: { 'Content-Type': 'text/event-stream' } },
      )
    }))
    server.use(
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [{ role: 'user', content: '断流测试已就绪' }], integrations: [], integration_traces: [],
      }))),
    )

    renderApp('/chat?user=kesepain&session=s1')
    // 全量并行跑 68 个测试文件时，默认 1 秒的 findBy 等待在慢机器上会超时；
    // 放宽到 6 秒，仍能检出历史加载被真实阻塞的问题。
    await screen.findByText('断流测试已就绪', undefined, { timeout: 6000 })
    const input = await screen.findByRole('textbox', { name: '消息内容' }, { timeout: 6000 })
    fireEvent.change(input, { target: { value: '模拟断流' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    expect((await screen.findAllByText('响应流在终态事件到达前结束，未收到最终状态')).length).toBeGreaterThan(0)
    expect(AudioMock).not.toHaveBeenCalled()
  })
})

function renderApp(path = '/chat', chatPage = <ChatPage />, settingsPage = <SettingsPage />) {
  let currentSearch = new URL(path, 'http://test').search
  let currentPathname = new URL(path, 'http://test').pathname
  let navigateRoute: ((target: string) => void) | undefined
  function LocationProbe() {
    const location = useLocation()
    currentSearch = location.search
    currentPathname = location.pathname
    return null
  }
  function NavigationProbe() {
    navigateRoute = useNavigate()
    return null
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <LocationProbe />
        <NavigationProbe />
        <Routes>
          <Route path="/" element={<AppShell />}>
            <Route path="chat" element={chatPage} />
            <Route path="settings" element={settingsPage} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return {
    unmount: view.unmount,
    getSearch: () => currentSearch,
    getPathname: () => currentPathname,
    navigate: (target: string) => {
      if (!navigateRoute) throw new Error('导航器尚未挂载')
      act(() => navigateRoute?.(target))
    },
    client,
  }
}

function conversationCommand(name: RegExp) {
  let dialog = screen.queryByRole('dialog', { name: '全局搜索与命令' })
  if (!dialog) {
    fireEvent.keyDown(document, { key: 'k', ctrlKey: true })
    dialog = screen.getByRole('dialog', { name: '全局搜索与命令' })
  }
  return within(dialog).getByRole('button', { name })
}

it('执行中刷新保留跨页并行工具，回执原位更新且不折叠已展开的参数', async () => {
  const tools = Array.from({ length: 31 }, (_, i) => ({
    name: 'tool-' + i, call_id: 'call-' + i, status: 'running', arguments_text: JSON.stringify({ path: 'path-' + i }),
  }))
  const full = cardHistory({
    user: 'kesepain', session_id: 's1', messages: [
      { role: 'user', content: '并行任务' }, { role: 'assistant', level: 'interim', content: '' },
    ], integrations: [{ integration_number: 1, response_closed: false }],
    integration_traces: [{ integration_number: 1, tools }], pagination: {},
  })
  let release!: () => void
  const result = new Promise<void>(resolve => { release = resolve })
  let finish!: () => void
  const wait = new Promise<void>(resolve => { finish = resolve })
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => HttpResponse.json({ run: {
      run_id: 'run_refresh', user: 'kesepain', source: 'web', session_id: 's1',
      cursor: 4, history_seq: 150, finished: false, stopping: false, snapshot_incomplete: false,
      events: [{ type: 'text_delta', content: '已接续' }], terminal: null,
    } })),
    http.get('/api/users/kesepain/sessions/s1/history', ({ request }) => {
      const q = new URL(request.url).searchParams
      if (q.get('before') !== '151') return HttpResponse.json(cardHistory({ messages: [] }))
      return HttpResponse.json({
        ...full, cards: full.cards.slice(2).slice(-Number(q.get('limit'))),
        pending_tools: q.get('view') === 'recovery' ? [full.cards[1]] : [],
        integrations: [{ ...full.integrations[0], initial_card: full.cards[0] }],
      })
    }),
    http.get('/api/runs/run_refresh/events', async ({ request }) => {
      if (new URL(request.url).searchParams.get('after') !== '4') {
        await wait
        return HttpResponse.json({ reset: false, events: [], cursor: 5, finished: false })
      }
      await result
      return HttpResponse.json({ reset: false, cursor: 5, finished: false, events: [{
        type: 'tool_call_result', tool_call_id: 'call-0', tool_name: 'tool-0', result: { ok: true, data: '回执到达' },
        metadata: { execution_id: 'exec_call-0', web_event_seq: 5 },
      }] })
    }),
  )
  const app = renderApp('/chat?user=kesepain&session=s1')
  try {
    await screen.findByText(assistantText('已接续'))
    expect(screen.getAllByText(/^tool-[0-9]+$/)).toHaveLength(31)
    const first = screen.getByText('tool-0').closest('button')!
    fireEvent.click(first)
    expect(first).toHaveAttribute('aria-expanded', 'true')
    release()
    await screen.findByText(/回执到达/)
    expect(screen.getByText('tool-0').closest('button')).toBe(first)
    expect(first).toHaveAttribute('aria-expanded', 'true')
    expect(first.closest('article')).toHaveTextContent('path-0')
    expect(screen.getAllByText(/^tool-[0-9]+$/)).toHaveLength(31)
  } finally { app.unmount(); release(); finish() }
})

it('刷新页面发现同一个后台运行，恢复历史与实时进度后仍可明确停止，不重发任务', async () => {
  let completed = false
  let released!: () => void
  let releaseDelta!: () => void
  let discoveries = 0
  const finished = new Promise<void>(resolve => { released = resolve })
  const receivedLive = new Promise<void>(resolve => { releaseDelta = resolve })
  const submissions: unknown[] = []
  const cancellations: Array<Record<string, unknown>> = []
  const snapshot = {
    run_id: 'run_recovery_existing', user: 'kesepain', source: 'web', session_id: 's1',
    cursor: 4, history_seq: 2, finished: false, stopping: false, snapshot_incomplete: false,
    events: [{ type: 'text_delta', content: '后台实时片段', metadata: { web_event_seq: 4 } }],
    terminal: null,
  }
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => {
      discoveries++
      return HttpResponse.json({ run: completed ? null : snapshot })
    }),
    http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
      user: 'kesepain', session_id: 's1',
      messages: [{ role: 'user', content: '原始任务不应再次提交' },
        { role: 'assistant', content: completed ? '已确认停止并保存' : '已保存的历史片段' }],
      pagination: { integration_count: 1 },
    }))),
    http.get('/api/runs/run_recovery_existing/events', async ({ request }) => {
      if (new URL(request.url).searchParams.get('after') === '4') {
        await receivedLive
        return HttpResponse.json({
          reset: false, cursor: 5, finished: false,
          events: [{ type: 'text_delta', content: '恢复后的增量', metadata: { web_event_seq: 5 } }],
        })
      }
      await finished
      return HttpResponse.json({
        reset: false, cursor: 6, finished: true,
        events: [{ type: 'done', metadata: { status: 'cancelled', committed: true, cancelled: true, web_event_seq: 6 } }],
      })
    }),
    http.post('/api/chat', async ({ request }) => {
      submissions.push(await request.json())
      return new HttpResponse(null, { status: 500 })
    }),
    http.post('/api/runs/run_recovery_existing/cancel', async ({ request }) => {
      cancellations.push(await request.json() as Record<string, unknown>)
      completed = true
      released()
      return HttpResponse.json({ run_id: snapshot.run_id, user: 'kesepain', session_id: 's1', status: 'stopping' })
    }),
  )
  const first = renderApp('/chat?user=kesepain&session=s1')
  try {
    await screen.findByText(assistantText('后台实时片段'))
    first.unmount()
    renderApp('/chat?user=kesepain&session=s1')
    expect((await screen.findByText(assistantText('后台实时片段'))).querySelector('.stream-text-reveal')).toBeNull()
    expect(screen.getAllByText('原始任务不应再次提交')).toHaveLength(1)
    expect(discoveries).toBeGreaterThanOrEqual(2)
    releaseDelta()
    const live = await screen.findByText(assistantText('后台实时片段恢复后的增量'))
    expect([...live.querySelectorAll('.stream-text-reveal')].map(node => node.textContent).join('')).toBe('恢复后的增量')
    fireEvent.click(screen.getByRole('button', { name: '停止生成' }))
    await screen.findByText('已确认停止并保存')
    await screen.findByRole('button', { name: '发送' })
    expect(cancellations).toEqual([expect.objectContaining({ user: 'kesepain', source: 'web', session_id: 's1' })])
    expect(submissions).toHaveLength(0)
    expect(screen.queryByText(assistantText('后台实时片段'))).not.toBeInTheDocument()
  } finally { releaseDelta(); released() }
})

it('离开恢复中的会话后释放实时快照，超过后台恢复保留期再返回仍读取最终历史', async () => {
  let completed = false
  let release!: () => void
  const finished = new Promise<void>(resolve => { release = resolve })
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => HttpResponse.json({ run: completed ? null : {
      run_id: 'run_recovery_expired', user: 'kesepain', source: 'web', session_id: 's1',
      cursor: 4, history_seq: 2, finished: false, stopping: false, snapshot_incomplete: false,
      events: [{ type: 'text_delta', content: '离开前的临时进度', metadata: { web_event_seq: 4 } }],
      terminal: null,
    } })),
    http.get('/api/users/kesepain/sessions/:sessionId/history', ({ params }) => HttpResponse.json(cardHistory({
      user: 'kesepain', session_id: params.sessionId,
      messages: params.sessionId === 's1' ? [{ role: 'user', content: '原任务' },
        { role: 'assistant', content: completed ? '缓冲过期后的最终历史' : '已保存片段' }] : [],
    }))),
    http.get('/api/runs/run_recovery_expired/events', async () => {
      await finished
      return HttpResponse.json({ reset: false, events: [], cursor: 4, finished: false })
    }),
  )
  const app = renderApp('/chat?user=kesepain&session=s1')
  try {
    await screen.findByText(assistantText('离开前的临时进度'))
    app.navigate('/chat?user=kesepain&session=s2')
    await screen.findByRole('button', { name: '发送' })
    completed = true
    release()
    await act(async () => {
      await app.client.invalidateQueries({ queryKey: ['history', 'kesepain', 's1'] })
    })
    app.navigate('/chat?user=kesepain&session=s1')
    await screen.findByText('缓冲过期后的最终历史')
    expect(screen.queryByText(assistantText('离开前的临时进度'))).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument()
  } finally { release() }
})

it('恢复后台运行时保留已保存的思考、工具进展与错误，并可继续提交本轮引导', async () => {
  let guidanceBody: Record<string, unknown> | undefined
  let releaseLive!: () => void
  const liveGate = new Promise<void>(resolve => { releaseLive = resolve })
  const snapshot = {
    run_id: 'run_recovery_flow', user: 'kesepain', source: 'web', session_id: 's1',
    cursor: 6, history_seq: 5, finished: false, stopping: false, snapshot_incomplete: false,
    events: [{ type: 'text_delta', content: '恢复后的实时正文', metadata: { web_event_seq: 6 } }],
    terminal: null,
  }
  const recoveryHistory = cardHistory({
    user: 'kesepain', source: 'web', session_id: 's1',
    messages: [
      { role: 'user', content: '原始任务' },
      { role: 'assistant', content: '', level: 'interim' },
    ],
    integrations: [{ integration_number: 1, response_closed: false, last_seq: 5 }],
    integration_traces: [{
      integration_number: 1,
      reasoning: '已保存的思考',
      tools: [
        { call_id: 'call_error', name: 'shell', status: 'error', elapsed_ms: 12,
          arguments_text: '{"command":"bad"}', arguments_truncated: false,
          result_text: '{"ok":false,"error":{"message":"命令失败"}}', result_truncated: false },
        { call_id: 'call_live', name: 'file', status: 'running', elapsed_ms: 3,
          arguments_text: '{"path":"notes.md"}', arguments_truncated: false,
          result_text: '', result_truncated: false },
      ],
    }],
  })
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => HttpResponse.json({ run: snapshot })),
    http.get('/api/users/kesepain/sessions/s1/history', ({ request }) => {
      const query = new URL(request.url).searchParams
      if (query.get('before') === '6') return HttpResponse.json(recoveryHistory)
      return HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [], integrations: [], integration_traces: [],
      }))
    }),
    http.get('/api/runs/run_recovery_flow/events', async () => {
      await liveGate
      return HttpResponse.json({ reset: false, events: [], cursor: 6, finished: false })
    }),
    http.post('/api/runs/run_recovery_flow/guidance', async ({ request }) => {
      guidanceBody = await request.json() as Record<string, unknown>
      return HttpResponse.json({ run_id: 'run_recovery_flow', status: 'accepted_current_run', queued: 1 })
    }),
  )
  const app = renderApp('/chat?user=kesepain&session=s1')
  try {
    expect(await screen.findByText('原始任务')).toBeInTheDocument()
    expect(await screen.findByText(reasoningText('已保存的思考'))).toBeInTheDocument()
    expect(await screen.findByText('shell')).toBeInTheDocument()
    expect(screen.getByText('file')).toBeInTheDocument()
    expect(screen.getByLabelText('失败')).toBeInTheDocument()
    expect(screen.getByLabelText('运行中')).toBeInTheDocument()
    fireEvent.click(screen.getByText('shell').closest('button')!)
    expect(await screen.findByText(/命令失败/)).toBeInTheDocument()
    expect(await screen.findByText(assistantText('恢复后的实时正文'))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '停止生成' })).toBeInTheDocument()
    const input = screen.getByRole('textbox', { name: '消息内容' })
    fireEvent.change(input, { target: { value: '恢复后补充引导' } })
    fireEvent.keyDown(input, { key: 'Enter', ctrlKey: true })
    await waitFor(() => expect(guidanceBody).toMatchObject({
      user: 'kesepain', source: 'web', session_id: 's1', guidance: '恢复后补充引导',
    }))
  } finally {
    app.unmount()
    releaseLive()
  }
})

it('恢复快照历史水位为 0 时仍读取正常历史与处理流程', async () => {
  let releaseLive!: () => void
  const liveGate = new Promise<void>(resolve => { releaseLive = resolve })
  const snapshot = {
    run_id: 'run_zero_history', user: 'kesepain', source: 'web', session_id: 's1',
    cursor: 0, history_seq: 0, finished: false, stopping: false, snapshot_incomplete: false,
    events: [], terminal: null,
  }
  const saved = cardHistory({
    user: 'kesepain', source: 'web', session_id: 's1',
    messages: [
      { role: 'user', content: '零水位原始任务' },
      { role: 'assistant', content: '', level: 'interim' },
    ],
    integrations: [{ integration_number: 1, response_closed: false, last_seq: 2 }],
    integration_traces: [{
      integration_number: 1,
      reasoning: '零水位思考',
      tools: [{ call_id: 'c1', name: 'shell', status: 'running' }],
    }],
  })
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => HttpResponse.json({ run: snapshot })),
    http.get('/api/users/kesepain/sessions/s1/history', ({ request }) => {
      const query = new URL(request.url).searchParams
      if (query.get('before') === '1') {
        return HttpResponse.json(cardHistory({
          user: 'kesepain', source: 'web', session_id: 's1',
          messages: [], integrations: [], integration_traces: [],
        }))
      }
      return HttpResponse.json(saved)
    }),
    http.get('/api/runs/run_zero_history/events', async () => {
      await liveGate
      return HttpResponse.json({ reset: false, events: [], cursor: 0, finished: false })
    }),
  )
  const app = renderApp('/chat?user=kesepain&session=s1')
  try {
    expect(await screen.findByText('零水位原始任务')).toBeInTheDocument()
    expect(await screen.findByText(reasoningText('零水位思考'))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '停止生成' })).toBeInTheDocument()
  } finally {
    app.unmount()
    releaseLive()
  }
})

it('停止恢复中的运行区分请求中、已请求、已停止和状态未知，且不靠中止 SSE 停止', async () => {
  let cancelAttempts = 0
  let releaseCancel: (() => void) | undefined
  let releaseLive!: () => void
  const liveGate = new Promise<void>(resolve => { releaseLive = resolve })
  let eventsSignal: AbortSignal | undefined
  const snapshot = {
    run_id: 'run_stop_states', user: 'kesepain', source: 'web', session_id: 's1',
    cursor: 1, history_seq: 0, finished: false, stopping: false, snapshot_incomplete: false,
    events: [{ type: 'text_delta', content: '等待停止的运行', metadata: { web_event_seq: 1 } }],
    terminal: null,
  }
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => HttpResponse.json({ run: snapshot })),
    http.get('/api/runs/run_stop_states/events', async ({ request }) => {
      eventsSignal = request.signal
      await liveGate
      return HttpResponse.json({
        reset: false, cursor: 2, finished: true,
        events: [{
          type: 'done',
          metadata: { status: 'cancelled', cancelled: true, committed: true, web_event_seq: 2 },
        }],
      })
    }),
    http.post('/api/runs/run_stop_states/cancel', async () => {
      cancelAttempts += 1
      if (cancelAttempts === 1) {
        return HttpResponse.json({ error: { message: '临时故障' } }, { status: 503 })
      }
      await new Promise<void>(resolve => { releaseCancel = resolve })
      return HttpResponse.json({
        run_id: 'run_stop_states', user: 'kesepain', session_id: 's1',
        status: 'stopping', requested: true, confirmed: false,
      })
    }),
  )
  const app = renderApp('/chat?user=kesepain&session=s1')
  try {
    expect(await screen.findByText(assistantText('等待停止的运行'))).toBeInTheDocument()
    fireEvent.click(await screen.findByRole('button', { name: '停止生成' }))
    expect(await screen.findByText('停止请求中…')).toBeInTheDocument()
    expect(await screen.findByText(/停止状态未知/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '停止生成' })).toBeEnabled()
    expect(cancelAttempts).toBe(1)
    expect(eventsSignal?.aborted).toBe(false)

    fireEvent.click(screen.getByRole('button', { name: '停止生成' }))
    await waitFor(() => expect(cancelAttempts).toBe(2))
    expect(await screen.findByText('停止请求中…')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '正在停止' })).toBeDisabled()
    expect(eventsSignal?.aborted).toBe(false)
    await waitFor(() => expect(releaseCancel).toBeDefined())
    releaseCancel!()
    expect(await screen.findByText('已请求停止，等待后台确认…')).toBeInTheDocument()
    expect(eventsSignal?.aborted).toBe(false)
    releaseLive()
    expect(await screen.findByText(/已停止/)).toBeInTheDocument()
    await screen.findByRole('button', { name: '发送' })
    expect(eventsSignal?.aborted).toBe(false)
  } finally {
    app.unmount()
    releaseLive()
    releaseCancel?.()
  }
})

it('恢复后的旧 Run 迟到事件不会污染同一会话的新 Run', async () => {
  let releaseOld!: () => void
  const oldGate = new Promise<void>(resolve => { releaseOld = resolve })
  let context: ShellOutletContext | undefined
  function Harness() {
    context = useOutletContext<ShellOutletContext>()
    return <ChatPage />
  }
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => HttpResponse.json({ run: {
      run_id: 'run_old', user: 'kesepain', source: 'web', session_id: 's1',
      cursor: 0, history_seq: 0, finished: false, stopping: false, snapshot_incomplete: false,
      events: [], terminal: null,
    } })),
    http.get('/api/runs/run_old/events', async () => {
      await oldGate
      return HttpResponse.json({
        reset: false, cursor: 2, finished: true,
        events: [
          {
            type: 'text_delta', content: '旧 Run 污染',
            metadata: { web_event_seq: 1 },
          },
          { type: 'done', metadata: { status: 'completed', committed: true, web_event_seq: 2 } },
        ],
      })
    }),
  )
  const app = renderApp('/chat?user=kesepain&session=s1', <Harness />)
  try {
    await screen.findByRole('button', { name: '停止生成' })
    await waitFor(() => expect(context?.chatRunId).toBe('run_old'))
    act(() => {
      context!.clearChatRun('kesepain', 's1')
      context!.setChatRunning(true, 'kesepain', 's1', 'run_new')
      context!.setChatRunId('run_new', 'kesepain', 's1')
      context!.setChatAbortController(new AbortController(), 'kesepain', 's1', 'run_new')
    })
    await waitFor(() => expect(context?.chatRunId).toBe('run_new'))
    releaseOld()
    await act(async () => { await delay(50) })
    expect(screen.queryByText('旧 Run 污染')).not.toBeInTheDocument()
    expect(Object.values(context!.chatRuns).flatMap(run => run.items)
      .some(item => item.kind === 'message' && item.content.includes('旧 Run 污染'))).toBe(false)
  } finally {
    app.unmount()
    releaseOld()
  }
})

it('恢复快照已标记 stopping 时显示已请求停止，终态到达后确认停止', async () => {
  let releaseLive!: () => void
  const liveGate = new Promise<void>(resolve => { releaseLive = resolve })
  let cancelRequests = 0
  const snapshot = {
    run_id: 'run_already_stopping', user: 'kesepain', source: 'web', session_id: 's1',
    cursor: 1, history_seq: 0, finished: false, stopping: true, snapshot_incomplete: false,
    events: [{ type: 'text_delta', content: '停止确认中', metadata: { web_event_seq: 1 } }],
    terminal: null,
  }
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => HttpResponse.json({ run: snapshot })),
    http.get('/api/runs/run_already_stopping/events', async () => {
      await liveGate
      return HttpResponse.json({
        reset: false, cursor: 2, finished: true,
        events: [{
          type: 'done',
          metadata: { status: 'cancelled', cancelled: true, committed: true, web_event_seq: 2 },
        }],
      })
    }),
    http.post('/api/runs/run_already_stopping/cancel', () => {
      cancelRequests += 1
      return HttpResponse.json({ status: 'stopping' })
    }),
  )
  const app = renderApp('/chat?user=kesepain&session=s1')
  try {
    expect(await screen.findByText('已请求停止，等待后台确认…')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '正在停止' })).toBeDisabled()
    releaseLive()
    expect(await screen.findByText(/已停止/)).toBeInTheDocument()
    await screen.findByRole('button', { name: '发送' })
    expect(cancelRequests).toBe(0)
  } finally {
    app.unmount()
    releaseLive()
  }
})

it('已结束的恢复快照不显示停止或引导控制', async () => {
  const snapshot = {
    run_id: 'run_finished_snapshot', user: 'kesepain', source: 'web', session_id: 's1',
    cursor: 2, history_seq: 1, finished: true, stopping: false, snapshot_incomplete: false,
    events: [],
    terminal: { type: 'done', metadata: { status: 'completed', committed: true, web_event_seq: 2 } },
  }
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => HttpResponse.json({ run: snapshot })),
    http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
      user: 'kesepain', source: 'web', session_id: 's1',
      messages: [{ role: 'user', content: '已结束任务' }, { role: 'assistant', content: '已保存结果' }],
      integrations: [], integration_traces: [],
    }))),
  )
  const app = renderApp('/chat?user=kesepain&session=s1')
  try {
    expect(await screen.findByText('已结束任务')).toBeInTheDocument()
    expect(screen.getByText('已保存结果')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: '消息内容' })).toBeEnabled()
  } finally {
    app.unmount()
  }
})

it.each([
  ['owner_unknown', '后台执行状态待核对。', false],
  ['interrupted', '上一次后台执行已中断，已保存的历史仍可查看。', true],
] as const)('持久执行状态 %s 不显示停止或引导控制', async (status, message, enabled) => {
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () =>
      HttpResponse.json({ run: null, execution: { status } })),
  )
  const app = renderApp('/chat?user=kesepain&session=s1')
  try {
    expect(await screen.findByText(message)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument()
    if (enabled) expect(screen.getByRole('textbox', { name: '消息内容' })).toBeEnabled()
    else expect(screen.getByRole('textbox', { name: '消息内容' })).toBeDisabled()
  } finally {
    app.unmount()
  }
})

it('owner_unknown 有明确绑定的 Shell 时可强制停止，期间防重复并在确认后解锁', async () => {
  let stopCalls = 0
  let stopped = false
  let releaseStop!: () => void
  const stopGate = new Promise<void>(resolve => { releaseStop = resolve })
  const initialShell = {
    job_id: 'job_stop_1', status: 'running', stoppable: true,
    requested: false, confirmed: false, reason: 'required_shell',
  }
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => HttpResponse.json({
      run: null,
      execution: stopped
        ? { status: 'interrupted', shells: [] }
        : { status: 'owner_unknown', blockers: { owner_unknown: 1, required_shell: 1 }, shells: [initialShell] },
    })),
    http.post('/api/users/kesepain/sessions/s1/execution/stop', async ({ request }) => {
      stopCalls += 1
      expect(new URL(request.url).searchParams.get('source')).toBe('web')
      await stopGate
      stopped = true
      return HttpResponse.json({
        user: 'kesepain', source: 'web', session_id: 's1',
        status: 'stopped', requested: true, confirmed: true,
        jobs: [{
          job_id: 'job_stop_1', status: 'cancelled', requested: true,
          confirmed: true, stoppable: false, reason: 'stopped',
        }],
        execution: { status: 'interrupted', shells: [] },
      })
    }),
  )
  const app = renderApp('/chat?user=kesepain&session=s1')
  try {
    expect(await screen.findByText('原执行已失联，停止遗留作业后可继续。')).toBeInTheDocument()
    const stop = await screen.findByRole('button', { name: '强制停止后台执行' })
    expect(screen.getByRole('textbox', { name: '消息内容' })).toBeDisabled()
    fireEvent.click(stop)
    expect(await screen.findByText('正在请求停止后台执行…')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '强制停止后台执行' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '强制停止后台执行' }))
    expect(stopCalls).toBe(1)
    releaseStop()
    expect(await screen.findByText('后台执行已停止，可继续发送消息。')).toBeInTheDocument()
    await waitFor(() => expect(screen.getByRole('textbox', { name: '消息内容' })).toBeEnabled())
    expect(screen.queryByRole('button', { name: '强制停止后台执行' })).not.toBeInTheDocument()
  } finally {
    releaseStop()
    app.unmount()
  }
})

it('owner_unknown 有归属不明 Shell 时不伪造强制停止按钮并说明锁定原因', async () => {
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => HttpResponse.json({
      run: null,
      execution: {
        status: 'owner_unknown', blockers: { owner_unknown: 1 },
        shells: [{
          job_id: 'job_unknown', status: 'running', stoppable: false,
          requested: false, confirmed: false, reason: 'owner_unknown',
        }],
      },
    })),
  )
  const app = renderApp('/chat?user=kesepain&session=s1')
  try {
    expect(await screen.findByText('仍有归属不明的后台 Shell 依赖，暂时不能继续发送消息。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '强制停止后台执行' })).not.toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: '消息内容' })).toBeDisabled()
  } finally {
    app.unmount()
  }
})

it('强制停止失败显示状态未知，未确认终态保持锁定并保留原因', async () => {
  let stopCalls = 0
  let releaseStop!: () => void
  let stopGate: Promise<void> | undefined
  let unverified = false
  const shell = () => unverified ? {
    job_id: 'job_stop_unknown', status: 'cancelled', stoppable: false,
    requested: true, confirmed: false, reason: 'execution_exit_unverified',
  } : {
    job_id: 'job_stop_unknown', status: 'running', stoppable: true,
    requested: false, confirmed: false, reason: 'required_shell',
  }
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => HttpResponse.json({
      run: null,
      execution: {
        status: 'owner_unknown', blockers: { owner_unknown: 1 },
        shells: [shell()],
      },
    })),
    http.post('/api/users/kesepain/sessions/s1/execution/stop', async () => {
      stopCalls += 1
      if (stopCalls === 1) {
        return HttpResponse.json({ error: { message: '临时故障' } }, { status: 503 })
      }
      await stopGate
      unverified = true
      return HttpResponse.json({
        user: 'kesepain', source: 'web', session_id: 's1',
        status: 'stopping', requested: true, confirmed: false,
        jobs: [{
          job_id: 'job_stop_unknown', status: 'cancelled', requested: true,
          confirmed: false, stoppable: false, reason: 'identity_unknown',
        }],
        execution: { status: 'owner_unknown', shells: [shell()] },
      })
    }),
  )
  const app = renderApp('/chat?user=kesepain&session=s1')
  try {
    fireEvent.click(await screen.findByRole('button', { name: '强制停止后台执行' }))
    expect(await screen.findByText(/后台执行停止状态未知/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '强制停止后台执行' })).toBeEnabled()
    expect(screen.getByRole('textbox', { name: '消息内容' })).toBeDisabled()

    stopGate = new Promise<void>(resolve => { releaseStop = resolve })
    fireEvent.click(screen.getByRole('button', { name: '强制停止后台执行' }))
    expect(await screen.findByText('正在请求停止后台执行…')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '强制停止后台执行' })).toBeDisabled()
    releaseStop()
    expect(await screen.findByText('已请求停止，等待后台确认…')).toBeInTheDocument()
    expect(await screen.findByText('后台 Shell 退出尚未确认，暂时不能继续发送消息。')).toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: '消息内容' })).toBeDisabled()
    expect(screen.queryByRole('button', { name: '强制停止后台执行' })).not.toBeInTheDocument()
  } finally {
    releaseStop?.()
    app.unmount()
  }
})

it('刷新后仍显示已请求停止的后台执行状态', async () => {
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => HttpResponse.json({
      run: null,
      execution: {
        status: 'owner_unknown', blockers: { owner_unknown: 1 },
        shells: [{
          job_id: 'job_requested', status: 'cancelling', stoppable: true,
          requested: true, confirmed: false, reason: 'required_shell',
        }],
      },
    })),
  )
  const app = renderApp('/chat?user=kesepain&session=s1')
  try {
    expect(await screen.findByText('已请求停止，等待后台确认…')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '强制停止后台执行' })).toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: '消息内容' })).toBeDisabled()
  } finally {
    app.unmount()
  }
})

it('interrupted 状态不伪造强制停止按钮', async () => {
  server.use(
    http.get('/api/users/kesepain/sessions/s1/run', () => HttpResponse.json({
      run: null,
      execution: {
        status: 'interrupted', shells: [{
          job_id: 'job_interrupted', status: 'running', stoppable: true,
          requested: false, confirmed: false, reason: 'required_shell',
        }],
      },
    })),
  )
  const app = renderApp('/chat?user=kesepain&session=s1')
  try {
    expect(await screen.findByText('上一次后台执行已中断，已保存的历史仍可查看。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '强制停止后台执行' })).not.toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: '消息内容' })).toBeEnabled()
  } finally {
    app.unmount()
  }
})

function runConversationCommand(name: RegExp) {
  fireEvent.click(conversationCommand(name))
}

function session(id: string, title: string, index: number): SessionSummary {
  return {
    session_id: id,
    window: `window-${index}`,
    title,
    integration_count: index,
    updated_at: `2026-07-${String(index).padStart(2, '0')}T08:00:00+00:00`,
  }
}

describe('历史个人标记与侧栏同步', () => {
  it('侧栏收藏后历史气泡读取全量计数，收藏过滤清除旧日期，并支持重命名同步', async () => {
    vi.stubGlobal('innerWidth', 1366)
    let record: SessionSummary = { ...session('s1', '标记验收对话', 1), title_source: 'manual', source: 'web', state: 'open' }
    const requests: URL[] = []
    server.use(
      http.get('/api/users/kesepain/sessions', ({ request }) => {
        const url = new URL(request.url)
        requests.push(url)
        return HttpResponse.json({ user: 'kesepain', source: 'all', favorites_count: record.favorite ? 1 : 0,
          sessions: url.searchParams.get('favorites_only') === 'true' && !record.favorite ? [] : [record] })
      }),
      http.patch('/api/users/kesepain/sessions/s1/marks', async ({ request }) => {
        record = { ...record, ...await request.json() as object }
        return HttpResponse.json({ user: 'kesepain', source: 'web', session: record })
      }),
      http.patch('/api/users/kesepain/sessions/s1', async ({ request }) => {
        record = { ...record, ...await request.json() as object }
        return HttpResponse.json({ user: 'kesepain', source: 'web', session: record })
      }),
    )
    renderApp('/chat?user=kesepain&session=s1')
    fireEvent.click(await screen.findByRole('button', { name: '对话操作 标记验收对话' }))
    fireEvent.click(screen.getByRole('menuitem', { name: '收藏' }))
    await waitFor(() => expect(screen.getByRole('button', { name: '对话操作 标记验收对话' })).toHaveAttribute('aria-expanded', 'false'))
    fireEvent.click(screen.getByTitle('搜索历史对话'))
    const drawer = screen.getByRole('dialog', { name: '历史对话' })
    fireEvent.click(await within(drawer).findByRole('button', { name: '收藏 1' }))
    await waitFor(() => expect(requests.some(url => url.searchParams.get('favorites_only') === 'true' && !url.searchParams.has('date'))).toBe(true))
    fireEvent.click(within(drawer).getByRole('button', { name: '对话操作 标记验收对话' }))
    fireEvent.click(screen.getByRole('menuitem', { name: '重命名' }))
    fireEvent.change(screen.getByRole('textbox', { name: '对话名称' }), { target: { value: '新的验收标题' } })
    fireEvent.click(screen.getByRole('button', { name: '保存名称' }))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
    expect(await within(drawer).findByRole('button', { name: '打开对话 新的验收标题' })).toBeInTheDocument()
    expect(screen.getAllByRole('button', { name: '对话操作 新的验收标题' })).toHaveLength(2)
  })
})

const createdResponse = (id: string, clientId: string) => ({
  user: 'kesepain', created: true, client_id: clientId, active_clients: 1,
  session: { session_id: id, source: 'web', state: 'open', integration_count: 0,
    window: '', title: '', updated_at: '2026-10-15T10:00:00Z' },
})

describe('新建对话关键路径', () => {

  it('首次返回已有计划时仍刷新正文，不漏掉首屏加载期间完成的任务结果', async () => {
    let historyReads = 0
    server.use(
      http.get('/api/users/kesepain/sessions/s1/history', () => {
        historyReads += 1
        return HttpResponse.json(cardHistory({ user: 'kesepain', source: 'web', session_id: 's1',
          messages: [{ role: 'user', content: 'Fixture question' }, { role: 'assistant',
            content: historyReads === 1 ? '等待任务完成' : '任务已完成后的归档' }],
          integrations: [], integration_traces: [] }))
      }),
      http.get('/api/users/kesepain/tasks', async () => {
        await delay(100)
        return HttpResponse.json({ user: 'kesepain',
          summary: { active_plans: 0, waiting_plans: 0, enabled_crons: 0, completed_plans: 1 },
          plans: [{ plan_id: 'plan_fixture', title: 'Fixture plan', description: 'Fixture only',
            source: 'web', session_id: 's1', status: 'completed', auto_accept: false,
            reminder: '', revision: 1, current_step: '', created_at: '', updated_at: '',
            progress: { completed: 0, total: 0, percent: 0 }, steps: [] }],
          cron_tasks: [], executions: [] })
      }),
    )
    renderApp('/chat?user=kesepain&session=s1')
    expect(await screen.findByText('任务已完成后的归档')).toBeInTheDocument()
    expect(historyReads).toBeGreaterThanOrEqual(2)
  })

  it('新标签使用创建回执即可读取正文，不等待慢列表、概览或重复租约请求', async () => {
    let release!: () => void
    const gate = new Promise<void>(resolve => { release = resolve })
    const overviewSessions: string[] = []
    let leaseCalls = 0
    let historyReads = 0
    server.use(
      http.post('/api/users/kesepain/sessions', async ({ request }) => {
        const body = await request.json() as { client_id: string }
        return HttpResponse.json(createdResponse('fast_tab', body.client_id))
      }),
      http.get('/api/users/kesepain/sessions', async () => { await gate }),
      http.get('/api/users/kesepain/overview', async ({ request }) => {
        overviewSessions.push(new URL(request.url).searchParams.get('session_id') || '')
        await gate
      }),
      http.post('/api/users/kesepain/sessions/fast_tab/lease', async () => {
        leaseCalls += 1
        await gate
        return HttpResponse.json({ leased: true })
      }),
      http.get('/api/users/kesepain/sessions/fast_tab/history', () => {
        historyReads += 1
        return HttpResponse.json(cardHistory({ user: 'kesepain', source: 'web', session_id: 'fast_tab',
          messages: [], integrations: [], integration_traces: [] }))
      }),
      http.get('/api/users/kesepain/tasks', async () => { await delay(100) }),
    )
    try {
      const app = renderApp('/chat?user=kesepain&new_session=1')
      await waitFor(() => expect(app.getSearch()).toBe('?user=kesepain&session=fast_tab'))
      await waitFor(() => expect(historyReads).toBe(1))
      expect(screen.getByRole('textbox', { name: '消息内容' })).toBeEnabled()
      expect(leaseCalls).toBe(0)
      expect(overviewSessions).toEqual(['fast_tab'])
      // Initial tasks loading must not invalidate and refetch the blank history.
      await act(async () => { await delay(150) })
      expect(historyReads).toBe(1)
    } finally { release() }
  })

  it('保存新建保持先关闭后创建，连点只执行一次且不再刷新旧空间概览', async () => {
    let closeCalls = 0
    let createCalls = 0
    let leaseCalls = 0
    let releaseClose!: () => void
    let releaseReads!: () => void
    const closeGate = new Promise<void>(resolve => { releaseClose = resolve })
    const readGate = new Promise<void>(resolve => { releaseReads = resolve })
    const overviewSessions: string[] = []
    const app = renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' })
    await waitFor(() => expect(app.client.getQueryState(['overview', 'kesepain', 's1'])?.status).toBe('success'))
    fireEvent.change(composer, { target: { value: '旧空间的草稿' } })
    server.use(
      http.post('/api/users/kesepain/sessions/s1/close', async () => {
        closeCalls += 1
        await closeGate
        return HttpResponse.json({ user: 'kesepain', closed: true, session_id: 's1' })
      }),
      http.post('/api/users/kesepain/sessions', async ({ request }) => {
        createCalls += 1
        const body = await request.json() as { client_id: string }
        return HttpResponse.json(createdResponse('fast_saved', body.client_id))
      }),
      http.get('/api/users/kesepain/overview', async ({ request }) => {
        overviewSessions.push(new URL(request.url).searchParams.get('session_id') || '')
        await readGate
      }),
      http.post('/api/users/kesepain/sessions/fast_saved/lease', () => {
        leaseCalls += 1
        return HttpResponse.json({ leased: true })
      }),
      http.get('/api/users/kesepain/sessions/fast_saved/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 'fast_saved',
        messages: [], integrations: [], integration_traces: [],
      }))),
    )
    try {
      runConversationCommand(/保存此对话，创建新对话/)
      runConversationCommand(/保存此对话，创建新对话/)
      await waitFor(() => expect(closeCalls).toBe(1))
      expect(createCalls).toBe(0)
      expect(overviewSessions).toEqual([])
      releaseClose()
      await waitFor(() => expect(app.getSearch()).toContain('session=fast_saved'))
      expect(createCalls).toBe(1)
      expect(closeCalls).toBe(1)
      expect(leaseCalls).toBe(0)
      await waitFor(() => expect(overviewSessions).toEqual(['fast_saved']))
      expect(screen.getByRole('textbox', { name: '消息内容' })).toBeEnabled()
      expect(useChatDraftStore.getState().drafts[chatDraftKey('kesepain', 's1')]).toBeUndefined()
    } finally { releaseClose(); releaseReads() }
  })

  it.each(['legacy', 'ordered', 'unconfirmed'])('保存关闭未完成时不新建、不丢草稿且可重试（%s）', async (mode) => {
    const deferred = mode !== 'unconfirmed'
    let closed = false
    let creates = 0
    server.use(
      http.post('/api/users/kesepain/sessions/s1/close', () => HttpResponse.json({
        user: 'kesepain', source: 'web', session_id: 's1', closed,
        deferred: !closed && deferred, active_clients: closed ? 0 : 1,
        ...(mode === 'ordered' ? { retry_after_seconds: 37 } : {}),
        memory: { status: closed ? 'queued' : 'skipped', reason: 'session_in_use_by_other_clients' },
      })),
      http.post('/api/users/kesepain/sessions', async ({ request }) => {
        creates += 1
        const body = await request.json() as { client_id: string }
        return HttpResponse.json(createdResponse('saved_after_retry', body.client_id))
      }),
      http.get('/api/users/kesepain/sessions/saved_after_retry/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 'saved_after_retry',
        messages: [], integrations: [], integration_traces: [],
      }))),
    )
    const app = renderApp('/chat?user=kesepain&session=s1')
    fireEvent.change(await screen.findByRole('textbox', { name: '消息内容' }), {
      target: { value: '关闭未完成时保留的草稿' },
    })
    runConversationCommand(/保存此对话，创建新对话/)
    const feedback = mode === 'ordered'
      ? '另有 1 个页面或客户端仍在使用此对话，尚未关闭，也未启动后台提取。请关闭其他页面后重试；旧页面停止心跳后，租约预计最多 37 秒过期。'
      : deferred
      ? '此对话仍被其他页面或客户端使用，尚未关闭，也未启动后台提取。请关闭其他页面后重试；异常断开的页面可能需要等待在线租约过期。'
      : '当前对话尚未确认关闭，未创建新对话，请重试。'
    expect(await screen.findByText(feedback)).toBeInTheDocument()
    await waitFor(() => expect(app.getSearch()).toContain('session=s1'))
    expect(creates).toBe(0)
    expect(useChatDraftStore.getState().drafts[chatDraftKey('kesepain', 's1')]?.text).toBe('关闭未完成时保留的草稿')
    await waitFor(() => expect(screen.getByRole('textbox', { name: '消息内容' })).toHaveValue('关闭未完成时保留的草稿'))
    expect(screen.getByText(feedback)).toBeInTheDocument()
    closed = true
    runConversationCommand(/保存此对话，创建新对话/)
    await waitFor(() => expect(app.getSearch()).toContain('session=saved_after_retry'))
    expect(creates).toBe(1)
    fireEvent.keyDown(document, { key: 'k', ctrlKey: true })
    expect(screen.queryByText(feedback)).not.toBeInTheDocument()
  })

  it('同一空间并发新建复用一次创建请求及同一个 Promise', async () => {
    let creates = 0
    let samePromise = false
    let results: Array<string | undefined> = []
    function CreationProbe() {
      const ctx = useOutletContext<ShellOutletContext>()
      return <button onClick={() => {
        const first = ctx.createNewSession()
        const second = ctx.createNewSession()
        samePromise = first === second
        void Promise.all([first, second]).then(value => { results = value })
      }}>并发新建</button>
    }
    server.use(http.post('/api/users/kesepain/sessions', async ({ request }) => {
      creates += 1
      await delay(50)
      const body = await request.json() as { client_id: string }
      return HttpResponse.json(createdResponse('single_create', body.client_id))
    }))
    const app = renderApp('/chat?user=kesepain&session=s1', <CreationProbe />)
    fireEvent.click(await screen.findByRole('button', { name: '并发新建' }))
    await waitFor(() => expect(results).toEqual(['single_create', 'single_create']))
    expect(creates).toBe(1)
    expect(samePromise).toBe(true)
    expect(app.getSearch()).toContain('session=single_create')
  })

  it('保存后新建失败保留原草稿，不自动恢复已关闭的空间', async () => {
    let restores = 0
    server.use(
      http.post('/api/users/kesepain/sessions', () =>
        HttpResponse.json({ error: { message: 'Fixture creation failed' } }, { status: 500 })),
      http.get('/api/users/kesepain/sessions/active', () => {
        restores += 1
        return HttpResponse.json({ user: 'kesepain', session: session('s1', 'Closed', 1) })
      }),
    )
    const app = renderApp('/chat?user=kesepain&session=s1')
    fireEvent.change(await screen.findByRole('textbox', { name: '消息内容' }), {
      target: { value: '创建失败时不能丢失的草稿' },
    })
    runConversationCommand(/保存此对话，创建新对话/)
    expect(await screen.findByText('Fixture creation failed')).toBeInTheDocument()
    expect(useChatDraftStore.getState().drafts[chatDraftKey('kesepain', 's1')].text)
      .toBe('创建失败时不能丢失的草稿')
    expect(app.getSearch()).not.toContain('session=s1')
    expect(restores).toBe(0)
  })
})

describe('AppShell navigation', () => {
  it('最近对话忽略旧折叠偏好，保留置顶入口但不再显示分组标题', async () => {
    vi.stubGlobal('innerWidth', 1366)
    localStorage.setItem('kemo-layout:kesepain', JSON.stringify({ folded: ['core', 'tools', 'system', 'pinned'], pinnedCollapsed: true }))
    server.use(http.get('/api/users/kesepain/sessions', () => HttpResponse.json({
      user: 'kesepain', source: 'web', sessions: [{ ...session('s1', '置顶样例', 1), title_source: 'manual', pinned: true }],
    })))
    renderApp('/chat?user=kesepain')
    const nav = within(screen.getByLabelText('主导航'))
    const recent = within(await nav.findByRole('region', { name: '最近对话' }))
    expect(await recent.findByText('置顶样例')).toBeVisible()
    expect(recent.getByLabelText('已置顶')).toBeVisible()
    expect(recent.queryByText(/已置顶\s*·/)).not.toBeInTheDocument()
    expect(recent.getByRole('button', { name: '筛选' })).toHaveAttribute('aria-expanded', 'false')
    expect(recent.getByRole('button', { name: '浏览全部历史' })).toBeVisible()
    expect(recent.queryByRole('link')).not.toBeInTheDocument()
    expect(nav.getAllByRole('link')).toHaveLength(14)
  })

  it('最近对话按网页来源分页筛选，收藏、置顶与标签可组合并清除', async () => {
    vi.stubGlobal('innerWidth', 1366)
    const pinned = { ...session('s2', '置顶会话', 2), pinned: true, favorite: true, title_source: 'manual' }
    const favorite = { ...session('s3', '早期收藏', 3), favorite: true, title_source: 'manual' }
    const current = { ...session('s1', '普通会话', 1), title_source: 'manual' }
    const queries: URLSearchParams[] = []
    let tagRequests = 0
    server.use(
      http.get('/api/users/kesepain/history/tags', ({ request }) => {
        tagRequests++
        const next = new URL(request.url).searchParams.get('offset') === '1'
        return HttpResponse.json({ user: 'kesepain', total: 2, offset: next ? 1 : 0,
          tags: [{ id: next ? 2 : 1, name: next ? '开发' : '随笔', archive_count: 1 }],
          has_more: !next, next_offset: next ? null : 1 })
      }),
      http.get('/api/users/kesepain/sessions', ({ request }) => {
        const params = new URL(request.url).searchParams
        const web = params.get('source') === 'web'
        if (web) queries.push(params)
        const tagged = params.get('tag_id') === '2'
        const more = web && !tagged && !params.has('before')
        return HttpResponse.json({ user: 'kesepain', source: web ? 'web' : 'all',
          sessions: !web ? [current, pinned] : tagged ? [favorite] : more ? [pinned] : [pinned, favorite],
          has_more: more, next_cursor: more ? 'page2' : '' })
      }),
    )
    renderApp('/chat?user=kesepain&session=s1')
    const recent = within(await screen.findByRole('region', { name: '最近对话' }))
    expect(await recent.findByText('普通会话')).toBeVisible()
    expect(recent.getAllByTitle(/会话$/).map(item => item.title)).toEqual(['置顶会话', '普通会话'])
    expect(tagRequests).toBe(0)
    const trigger = recent.getByRole('button', { name: '筛选' })
    fireEvent.click(trigger)
    const panel = within(screen.getByRole('dialog', { name: '筛选' }))
    fireEvent.click(await panel.findByText('加载更多'))
    await panel.findByText('开发')
    fireEvent.click(panel.getByText('已收藏'))
    fireEvent.click(await recent.findByText('加载更多'))
    expect(await recent.findByText('早期收藏')).toBeVisible()
    expect(queries.at(-1)?.get('before')).toBe('page2')
    expect(recent.getAllByText('置顶会话')).toHaveLength(1)
    expect(recent.queryByText('普通会话')).toBeNull()
    fireEvent.click(panel.getByText('已置顶'))
    expect(recent.queryByText('早期收藏')).toBeNull()
    fireEvent.click(panel.getByText('开发'))
    expect(await recent.findByText('没有匹配的对话')).toBeVisible()
    expect(queries.at(-1)?.get('favorites_only')).toBe('true')
    expect(queries.at(-1)?.get('tag_id')).toBe('2')
    expect(queries.at(-1)?.has('before')).toBe(false)
    fireEvent.click(panel.getByText('已置顶'))
    expect(await recent.findByText('早期收藏')).toBeVisible()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(trigger).toHaveFocus()
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(trigger)
    const reopened = within(screen.getByRole('dialog', { name: '筛选' }))
    expect(reopened.getByRole('button', { name: '开发' })).toHaveAttribute('aria-pressed', 'true')
    fireEvent.click(reopened.getByText('最近'))
    await waitFor(() => expect(queries.at(-1)?.get('recent_first')).toBe('true'))
    expect(queries.at(-1)?.get('tag_id')).toBe('2')
    expect(queries.at(-1)?.get('favorites_only')).toBe('true')
    fireEvent.click(reopened.getByText('已置顶'))
    await waitFor(() => expect(queries.at(-1)?.get('pinned_only')).toBe('true'))
    expect(queries.at(-1)?.get('recent_first')).toBe('true')
    fireEvent.click(reopened.getByText('全部'))
    expect(reopened.getByRole('button', { name: '最近' })).toHaveAttribute('aria-pressed', 'false')
    expect(recent.getByText('普通会话')).toBeVisible()
    fireEvent.pointerDown(document.body)
    expect(screen.queryByRole('dialog', { name: '筛选' })).toBeNull()
  })

  it('平板默认图标轨，图标仍可点击，隐藏后能恢复导航', async () => {
    vi.stubGlobal('innerWidth', 1024)
    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByTitle('搜索历史对话')
    const sidebar = screen.getByLabelText('主导航')
    expect(sidebar).not.toHaveAttribute('inert')
    expect(within(sidebar).getByRole('link', { name: '任务中枢' })).toHaveAttribute('title', '任务中枢')
    const taskLink = within(sidebar).getByRole('link', { name: '任务中枢' })
    act(() => taskLink.focus())
    expect(screen.getByRole('tooltip')).toHaveTextContent('任务中枢')
    expect(taskLink).not.toHaveAttribute('title')
    fireEvent.keyDown(taskLink, { key: 'Escape' })
    expect(screen.queryByRole('tooltip')).toBeNull()
    expect(screen.queryByRole('button', { name: '隐藏侧边栏' })).not.toBeInTheDocument()
    expect(within(sidebar).getByRole('button', { name: '展开侧边栏' })).toBeInTheDocument()
    fireEvent.click(screen.getByTitle('界面比例'))
    const toggle = screen.getByRole('button', { name: '隐藏侧边栏' })
    fireEvent.click(toggle)
    expect(sidebar).toHaveAttribute('inert')
    expect(screen.getByRole('button', { name: '显示侧边栏' })).toBe(toggle)
    fireEvent.click(toggle)
    expect(sidebar).not.toHaveAttribute('inert')
    expect(toggle).toHaveAccessibleName('隐藏侧边栏')
    fireEvent.click(toggle)
    expect(sidebar).toHaveAttribute('inert')
    fireEvent.click(screen.getByRole('button', { name: '展开侧边栏' }))
    expect(sidebar).not.toHaveAttribute('inert')
    expect(within(sidebar).getByRole('group', { name: '资源与系统' })).toBeInTheDocument()
  })

  it('使用新版侧栏图标，选择或重复点击当前入口会重播图标而保留导航链接', async () => {
    renderApp('/chat?user=kesepain&session=s1', <p>对话页</p>, <h1>配置页</h1>)
    const nav = within(screen.getByLabelText('主导航'))
    expect(nav.getAllByRole('link').map(link => link.getAttribute('aria-label'))).toEqual([
      '对话', '任务中枢', '知识库', '记忆', '子智能体', '工具与技能', '感知', '拓展', '能力市场',
      '文件空间', '外部消息', '运行诊断', '身份与人格', '配置',
    ])
    expect(nav.getByRole('link', { name: '能力市场' })).toHaveAttribute('href', '/store?user=kesepain&session=s1')
    expect(nav.getByRole('link', { name: '任务中枢' }).querySelector('.ki-draw-2')).not.toBeNull()
    expect(nav.getByRole('link', { name: '记忆' }).querySelector('.ki-mem-back')).not.toBeNull()
    expect(nav.getByRole('link', { name: '外部消息' }).querySelector('.ki-message-bubble rect')).not.toBeNull()
    expect(nav.getByRole('link', { name: '运行诊断' }).querySelector('.ki-ekg-path')).not.toBeNull()
    expect(nav.getByRole('link', { name: '对话', current: 'page' })).toBeInTheDocument()

    const settings = nav.getByRole('link', { name: '配置' })
    const before = settings.querySelector('svg')
    fireEvent.click(settings)
    await screen.findByRole('heading', { name: '配置页' })
    expect(nav.getByRole('link', { name: '配置', current: 'page' })).toBe(settings)
    expect(settings).toHaveAttribute('data-icon-playing', 'true')
    const first = settings.querySelector('svg')
    expect(first).not.toBe(before)
    fireEvent.click(settings)
    expect(settings.querySelector('svg')).not.toBe(first)
  })

  it('加载真实用户并展示空聊天入口', async () => {
    vi.stubGlobal('innerWidth', 1366)
    renderApp('/chat')
    await waitFor(() => expect(screen.getAllByText('kesepain').length).toBeGreaterThan(0))
    await waitFor(() => expect(localStorage.getItem('kemo-last-active-user')).toBe('kesepain'))
    expect(await screen.findByText(/kemo-agent 已就绪/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '切换当前用户' })).toBeInTheDocument()
    const nav = within(screen.getByLabelText('主导航'))
    expect(nav.queryByRole('button', { name: '全局搜索与命令' })).not.toBeInTheDocument()
    for (const name of ['核心工作区', '运行能力', '资源与系统']) {
      expect(nav.getByRole('group', { name })).not.toHaveAttribute('aria-expanded')
      expect(nav.queryByText(name)).not.toBeInTheDocument()
      expect(nav.queryByRole('button', { name })).not.toBeInTheDocument()
    }
  })

  it('欢迎页移除快捷开始栏但保留其他入口', async () => {
    renderApp('/chat?user=kesepain')

    expect(await screen.findByText(/kemo-agent 已就绪/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /查看当前感知情况/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /查看拓展模块状态/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /诊断运行状态/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /创建定时任务/ })).not.toBeInTheDocument()
    expect(screen.getByText('系统状态')).toBeInTheDocument()
    expect(screen.getByText('总 Token')).toBeInTheDocument()
    expect(screen.getByText('Token 命中率')).toBeInTheDocument()
    expect(screen.getByText('输出 Token')).toBeInTheDocument()
    const rate = await screen.findByText('45.2%')
    expect(rate.closest('.welcome-cache-gauge')?.querySelector('svg')).toHaveAttribute('aria-hidden', 'true')
  })

  it('首屏后预取更早RAW到内存，向上滚动直接复用且保留首屏小页', async () => {
    const requestedBefore: Array<string | null> = []
    server.use(http.get('/api/users/kesepain/sessions/s1/history', ({ request }) => {
      const url = new URL(request.url)
      requestedBefore.push(url.searchParams.get('before'))
      expect(url.searchParams.get('limit')).toBe(url.searchParams.has('before') ? '100' : '20')
      if (url.searchParams.get('before') === '41') {
        return HttpResponse.json(cardHistory({
          user: 'kesepain', source: 'web', session_id: 's1',
          messages: [
            { role: 'user', content: '第1条问题' },
            { role: 'assistant', content: '第1条回复' },
          ],
          integrations: [], integration_traces: [],
          pagination: { limit: 20, first_seq: 1, last_seq: 2, integration_count: 21, first_integration_number: 1, last_integration_number: 1, has_more_before: false, next_before: null },
        }))
      }
      return HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [
          { role: 'user', content: '第21条问题' },
          { role: 'assistant', content: '第21条回复' },
        ],
        integrations: [], integration_traces: [],
        pagination: { limit: 20, first_seq: 41, last_seq: 42, integration_count: 21, first_integration_number: 21, last_integration_number: 21, has_more_before: true, next_before: 41 },
      }))
    }))
    const app = renderApp('/chat?user=kesepain&session=s1')

    expect(await screen.findByText('第21条问题')).toBeInTheDocument()
    await waitFor(() => expect(app.client.getQueryState(
      ['history', 'kesepain', 's1', 'page', 41],
    )?.status).toBe('success'))
    expect(screen.queryByText('第1条问题')).not.toBeInTheDocument()
    expect(screen.queryByText('正在加载更早对话…')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '加载更早对话' })).not.toBeInTheDocument()
    const chatScroll = document.querySelector<HTMLElement>('.chat-scroll')
    expect(chatScroll).not.toBeNull()
    chatScroll!.scrollTop = 300
    fireEvent.scroll(chatScroll!)
    chatScroll!.scrollTop = 100
    fireEvent.scroll(chatScroll!)
    expect(await screen.findByText('第1条问题')).toBeInTheDocument()
    expect(requestedBefore).toContain(null)
    expect(requestedBefore).toContain('41')
    expect(requestedBefore.filter(Boolean)).toEqual(['41'])
    expect(screen.getByText('已到达对话开头')).toBeInTheDocument()
  })

  it('长轮次滚动不展开，过程按轮次加载，工具正文按执行记录加载', async () => {
    const calls: string[] = []
    const head = cardHistory({
      user: 'kesepain', session_id: 's1',
      messages: [{ role: 'user', content: '长任务' }, { role: 'assistant', content: '长任务已完成' }],
      integrations: [{ integration_number: 1, response_closed: true, status: 'completed', has_process: true,
        final_seq: 1487, tool_calls: 425 }],
      pagination: { cursor_unit: 'integration', total_cards: 1487, first_seq: 1, last_seq: 1487,
        first_integration_number: 1, last_integration_number: 1, integration_count: 1, has_more_before: false },
    })
    head.cards[1].seq = head.integrations[0].last_seq = 1487
    server.use(http.get('/api/users/kesepain/sessions/s1/history', ({ request }) => {
      const params = new URL(request.url).searchParams
      const view = params.get('view')!
      calls.push(view)
      if (view === 'turns') return HttpResponse.json(head)
      expect(params.get('integration_id')).toBe('i_1')
      const detail = view === 'tool'
      if (detail) expect(params.get('tool_seq')).toBe('8')
      return HttpResponse.json({ ...head, messages: [], cards: [{
        raw_kind: 'tool_result', card_id: 'receipt', integration_id: 'i_1', seq: detail ? 8 : 3,
        tool: { call_id: 'call', execution_id: 'exec', name: 'file', status: 'success',
          arguments_text: '{}', result_text: detail ? '仅按需返回' : '', detail_seq: detail ? undefined : 8 },
      }] })
    }))
    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('长任务已完成')
    const scroll = document.querySelector('.chat-scroll')!
    for (let i = 0; i < 5; i++) fireEvent.wheel(scroll, { deltaY: -240 })
    expect(calls).toEqual(['turns'])
    const toggle = screen.getByRole('button', { name: '展开处理过程' })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(toggle)
    const tool = await screen.findByRole('button', { name: /file/ })
    expect(calls).toEqual(['turns', 'process'])
    fireEvent.click(tool)
    expect(await screen.findByText('仅按需返回')).toBeVisible()
    fireEvent.click(toggle)
    expect(screen.queryByText('仅按需返回')).toBeNull()
    expect(screen.getByText('长任务已完成')).toBeVisible()
    expect(calls).toEqual(['turns', 'process', 'tool'])
  })

  it('330 轮历史直接读取目标附近，双向翻页不污染最新页并可恢复跟随', async () => {
    server.use(http.get('/api/users/kesepain/sessions/s2/history', () => HttpResponse.json(cardHistory({
      user: 'kesepain', session_id: 's2', messages: [{ role: 'user', content: '新空间的发言' }],
    }))))
    const roundCount = 330
    const full = cardHistory({
      user: 'kesepain', session_id: 's1',
      messages: Array.from({ length: roundCount }, (_, index) => [
        { role: 'user', content: `导航问题${index + 1}` },
        { role: 'assistant', content: `导航回答${index + 1}` },
      ]).flat(),
    })
    const requestedBefore: Array<string | null> = []
    let releasePage!: () => void
    const gate = new Promise<void>((resolve) => { releasePage = resolve })
    server.use(http.get('/api/users/kesepain/sessions/s1/history', async ({ request }) => {
      const params = new URL(request.url).searchParams
      const before = params.get('before')
      const limit = Number(params.get('limit'))
      requestedBefore.push(before)
      expect(limit).toBe(before ? 40 : 20)
      if (before === '77') await gate
      const end = before ? Number(before) - 1 : full.cards.length
      const cards = full.cards.slice(Math.max(0, end - limit), end)
      const firstSeq = cards[0].seq
      const integrationIds = new Set(cards.map((card) => card.integration_id))
      const integrations = full.integrations.filter((item) => integrationIds.has(item.integration_id))
      return HttpResponse.json({
        ...full, cards, messages: cards.flatMap((card) => card.message ? [card.message] : []),
        integrations,
        ...(!before ? { user_messages: full.messages.filter((message) => message.role === 'user') } : {}),
        pagination: {
          limit, total_cards: full.cards.length, first_seq: firstSeq, last_seq: end,
          integration_count: roundCount, first_integration_number: integrations[0].integration_number,
          last_integration_number: integrations.at(-1)?.integration_number,
          has_more_before: firstSeq > 1, next_before: firstSeq > 1 ? firstSeq : null, cursor_unit: 'raw_seq',
        },
      })
    }))
    const app = renderApp('/chat?user=kesepain&session=s1', <ChatPage />, <div>其他页面</div>)
    const key = ['history', 'kesepain', 's1']
    await screen.findByText('导航问题330')
    await waitFor(() => expect(app.client.getQueryState([...key, 'page', 641, 40])?.status).toBe('success'))
    const scroll = document.querySelector<HTMLDivElement>('.chat-scroll')!
    const scrollTo = vi.fn(({ top }: { top: number }) => { scroll.scrollTop = top })
    Object.defineProperties(scroll, { scrollTo: { value: scrollTo }, clientHeight: { value: 600 } })
    const originalBounds = HTMLElement.prototype.getBoundingClientRect
    const targetId = 'history_card_s1_47_user'
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      if (this.dataset.userMessageId === targetId) return { top: 800, bottom: 848, height: 48 } as DOMRect
      if (this === scroll) return { top: 100, bottom: 700, height: 600 } as DOMRect
      return originalBounds.call(this)
    })
    fireEvent.click(screen.getByRole('button', { name: '用户消息历史' }))
    const list = within(screen.getByRole('list'))
    expect(list.getAllByRole('listitem')).toHaveLength(60)
    expect(screen.getByText(`${roundCount} 轮对话`)).toBeInTheDocument()
    fireEvent.change(screen.getByRole('searchbox', { name: '搜索本对话的用户消息' }), { target: { value: '导航问题24' } })
    expect(scroll.querySelector(`[data-user-message-id="${targetId}"]`)).toBeNull()
    expect(requestedBefore).toEqual([null, '641'])
    try {
      fireEvent.click(list.getByRole('button', { name: '第 24 轮 导航问题24' }))
      await waitFor(() => expect(requestedBefore).toEqual([null, '641', '77']))
      expect(screen.getByText('正在定位消息…')).toBeVisible()
      expect(scroll.querySelector(`[data-user-message-id="${targetId}"]`)).toBeNull()
    } finally {
      releasePage()
    }
    expect(await within(scroll).findByText('导航问题24')).toBeInTheDocument()
    expect(await within(scroll).findByText('导航回答24')).toBeInTheDocument()
    await waitFor(() => expect(scrollTo.mock.calls).toEqual([[{ top: 424, behavior: 'instant' }]]))
    fireEvent.scroll(scroll)
    await waitFor(() => expect(app.client.getQueryState([...key, 'page', 37, 40])?.status).toBe('success'))
    expect(requestedBefore).toEqual([null, '641', '77', '37'])
    expect(app.client.getQueryData<{ pageParams: unknown[] }>(key)?.pageParams).toEqual([undefined])
    expect(Array.from(scroll.querySelectorAll('.msg.is-user .bubble'), node => node.textContent))
      .toEqual(Array.from({ length: 20 }, (_, i) => `导航问题${i + 19}`))
    scroll.scrollTop = 0
    fireEvent.wheel(scroll, { deltaY: -50 })
    expect(await within(scroll).findByText('导航问题1')).toBeInTheDocument()
    for (const round of [58, 78, 98]) {
      fireEvent.wheel(scroll, { deltaY: 50 })
      expect(await within(scroll).findByText(`导航问题${round}`)).toBeInTheDocument()
      expect(scroll.querySelectorAll('.msg.is-user').length).toBeLessThanOrEqual(60)
    }
    expect(within(scroll).queryByText('导航问题1')).toBeNull()
    expect(within(scroll).queryByRole('button', { name: '编辑后重发' })).toBeNull()
    await act(async () => { app.navigate('/chat?user=kesepain&session=s2') })
    await screen.findByText('新空间的发言')
    expect(screen.queryByText('导航问题98')).toBeNull()
    await act(async () => { app.navigate('/chat?user=kesepain&session=s1') })
    expect(await screen.findByText('导航问题98')).toBeInTheDocument()
    Object.defineProperties(scroll, { scrollHeight: { value: 4000 } })
    scroll.scrollTop = 735
    fireEvent.scroll(scroll)
    await act(async () => { app.navigate('/settings?user=kesepain') })
    await screen.findByText('其他页面')
    await act(async () => { app.navigate('/chat?user=kesepain&session=s1') })
    await screen.findByText('导航问题98')
    const restored = document.querySelector<HTMLDivElement>('.chat-scroll')!
    expect(restored.scrollTop).toBe(735)

    // Evict the old window: return via the user index, not by applying 735px to the newest page.
    const row = within(restored).getByText('导航问题80').closest<HTMLElement>('[data-user-message-id]')!
    Object.defineProperty(row, 'getBoundingClientRect', { value: () => ({ top: -40, bottom: 20, height: 60 }) })
    await act(async () => { app.navigate('/settings?user=kesepain') })
    await screen.findByText('其他页面')
    app.client.removeQueries({ queryKey: key })
    await act(async () => { app.navigate('/chat?user=kesepain&session=s1') })
    await screen.findByText('导航问题80')
    const reloaded = document.querySelector<HTMLDivElement>('.chat-scroll')!
    expect(reloaded.scrollTop).toBe(40)
    fireEvent.click(screen.getByRole('button', { name: '继续跟随最新回复' }))
    expect(await within(reloaded).findByText('导航回答330')).toBeInTheDocument()
    expect(within(reloaded).queryByText('导航问题24')).toBeNull()
    expect(screen.getByRole('status')).not.toHaveTextContent('正在定位消息')
  })

  it('重复点击同一发言时每页只加载一次，定位完成后仍能手动翻页', async () => {
    const full = cardHistory({
      user: 'kesepain', session_id: 's1',
      messages: Array.from({ length: 8 }, (_, i) => ({
        role: 'user', integration_number: i + 1, content: `历史问题 ${i + 1}`,
      })),
    })
    const cursors: number[] = []
    const fetchNextPage = vi.spyOn(InfiniteQueryObserver.prototype, 'fetchNextPage')
    let releasePage!: () => void
    const gate = new Promise<void>(resolve => { releasePage = resolve })
    server.use(http.get('/api/users/kesepain/sessions/s1/history', async ({ request }) => {
      const before = Number(new URL(request.url).searchParams.get('before'))
      if (before) cursors.push(before)
      if (before === 6) await gate
      const round = before ? before - 1 : 8
      return HttpResponse.json({
        ...full,
        cards: full.cards.slice(round - 1, round), messages: full.messages.slice(round - 1, round),
        integrations: full.integrations.slice(round - 1, round),
        ...(!before ? { user_messages: full.messages } : {}),
        pagination: {
          limit: before ? 100 : 20, total_cards: 8, first_seq: round, last_seq: round,
          integration_count: 8, first_integration_number: round, last_integration_number: round,
          has_more_before: round > 1, next_before: round > 1 ? round : null, cursor_unit: 'raw_seq',
        },
      })
    }))
    const app = renderApp('/chat?user=kesepain&session=s1')
    const key = ['history', 'kesepain', 's1']
    const pages = () => app.client.getQueryData<{ pageParams: Array<number | undefined> }>(key)?.pageParams
    await screen.findByText('历史问题 8')
    const trigger = screen.getByRole('button', { name: '用户消息历史' })
    const selectTarget = () => {
      fireEvent.click(trigger)
      fireEvent.click(within(screen.getByRole('list')).getByRole('button', { name: '第 3 轮 历史问题 3' }))
    }
    try {
      selectTarget()
      await waitFor(() => expect(cursors).toEqual([8, 7, 6]))
      expect(pages()).toEqual([undefined, 8, 7])
      expect(screen.getByText('正在定位消息…')).toBeVisible()
      selectTarget()
      expect(fetchNextPage).toHaveBeenCalledTimes(3)
    } finally {
      releasePage()
    }

    expect(await screen.findByText('历史问题 3')).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByText('正在定位消息…')).not.toBeInTheDocument())
    // 下一游标依然可以预取，但不应自动挂载到正文。
    await waitFor(() => expect(app.client.getQueryState([...key, 'page', 3])?.status).toBe('success'))
    expect(cursors).toEqual([8, 7, 6, 5, 4, 3])
    expect(pages()).toEqual([undefined, 8, 7, 6, 5, 4])
    expect(fetchNextPage).toHaveBeenCalledTimes(5)
    expect(screen.queryByText('历史问题 2')).not.toBeInTheDocument()

    const scroll = document.querySelector<HTMLDivElement>('.chat-scroll')!
    scroll.scrollTop = 300
    fireEvent.scroll(scroll)
    scroll.scrollTop = 100
    fireEvent.scroll(scroll)
    expect(await screen.findByText('历史问题 2')).toBeInTheDocument()
    expect(pages()).toEqual([undefined, 8, 7, 6, 5, 4, 3])
    expect(cursors.filter(cursor => cursor === 3)).toHaveLength(1)
    expect(fetchNextPage).toHaveBeenCalledTimes(6)
  })

  it('长会话的目标序号已被另一张卡片替换时拒绝跳转并保留当前页', async () => {
    const current = cardHistory({
      user: 'kesepain', session_id: 's1',
      messages: [{ role: 'user', content: '当前话题' }],
      pagination: { first_seq: 301, first_integration_number: 3, integration_count: 3,
        has_more_before: true, next_before: 301 },
    })
    const cursors: Array<string | null> = []
    server.use(http.get('/api/users/kesepain/sessions/s1/history', ({ request }) => {
      const before = new URL(request.url).searchParams.get('before')
      cursors.push(before)
      if (!before) return HttpResponse.json({
        ...current, user_messages: [
          { card_id: 'removed', seq: 33, integration_number: 1, role: 'user', content: '已移除的话题' },
          ...current.messages,
        ],
      })
      return HttpResponse.json(cardHistory({
        user: 'kesepain', session_id: 's1',
        messages: Array.from({ length: 40 }, () => ({ role: 'user', content: '同序号的其他发言' })),
        pagination: { first_seq: Number(before) - 40, integration_count: 3 },
      }))
    }))
    const app = renderApp('/chat?user=kesepain&session=s1')
    const key = ['history', 'kesepain', 's1']
    await screen.findByText('当前话题')
    await waitFor(() => expect(app.client.getQueryState([...key, 'page', 301, 40])?.status).toBe('success'))
    fireEvent.click(screen.getByRole('button', { name: '用户消息历史' }))
    fireEvent.click(within(screen.getByRole('list')).getByRole('button', { name: '第 1 轮 已移除的话题' }))

    expect(await screen.findByText('消息定位失败：这条发言已不在当前对话中，请刷新后重试。')).toBeInTheDocument()
    expect(screen.getByText('当前话题')).toBeInTheDocument()
    expect(screen.queryByText('同序号的其他发言')).toBeNull()
    expect(screen.getByRole('status')).not.toHaveTextContent('正在定位消息')
    expect(app.client.getQueryData<{ pageParams: unknown[] }>(key)?.pageParams).toEqual([undefined])
    expect(cursors).toEqual([null, '301', '63'])
  })

  it('逐页请求失败后停止并支持手动重试，切空间后不继续旧定位', async () => {
    const full = cardHistory({
      user: 'kesepain', session_id: 's1',
      messages: [
        { role: 'user', content: '较早导航问题' }, { role: 'assistant', content: '较早结果' },
        { role: 'user', content: '当前导航问题' }, { role: 'assistant', content: '当前结果' },
      ],
    })
    let releaseFailure!: () => void
    const failureGate = new Promise<void>((resolve) => { releaseFailure = resolve })
    let releasePage!: () => void
    const gate = new Promise<void>((resolve) => { releasePage = resolve })
    let targetRequests = 0
    server.use(http.get('/api/users/kesepain/sessions/s2/history', () => HttpResponse.json(cardHistory({
      user: 'kesepain', session_id: 's2', messages: [{ role: 'user', content: '另一个空间' }],
    }))))
    server.use(http.get('/api/users/kesepain/sessions/s1/history', async ({ request }) => {
      const before = new URL(request.url).searchParams.get('before')
      if (before === '3') {
        targetRequests += 1
        if (targetRequests === 1) {
          await failureGate
          return HttpResponse.json({ error: { message: 'navigation offline' } }, { status: 503 })
        }
        await gate
      }
      const cards = before ? full.cards.slice(0, Number(before) - 1) : full.cards.slice(2)
      return HttpResponse.json({
        ...full, cards, messages: cards.flatMap((card) => card.message ? [card.message] : []),
        integrations: full.integrations.slice(before ? 0 : 1, before ? 1 : 2),
        ...(!before ? { user_messages: full.messages.filter((message) => message.role === 'user') } : {}),
        pagination: { limit: before ? 100 : 20, total_cards: 4, first_seq: before ? 1 : 3, last_seq: cards.at(-1)?.seq,
          integration_count: 2, first_integration_number: before ? 1 : 2, last_integration_number: before ? 1 : 2,
          has_more_before: !before, next_before: before ? null : 3, cursor_unit: 'raw_seq' },
      })
    }))
    const app = renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('当前导航问题')
    expect(screen.queryByText(/消息定位失败/)).not.toBeInTheDocument()
    const trigger = screen.getByRole('button', { name: /用户消息历史/ })
    const selectTarget = () => {
      fireEvent.click(trigger)
      fireEvent.click(within(screen.getByRole('list')).getByRole('button', { name: '第 1 轮 较早导航问题' }))
    }
    try {
      selectTarget()
      await waitFor(() => expect(targetRequests).toBe(1))
      expect(screen.getByRole('status')).toHaveTextContent('正在定位消息')
    } finally {
      releaseFailure()
    }
    expect(await screen.findByText(/消息定位失败.*navigation offline/)).toBeInTheDocument()
    expect(screen.getByRole('status')).not.toHaveTextContent('正在定位消息')
    try {
      selectTarget()
      await waitFor(() => expect(targetRequests).toBe(2))
      expect(screen.getByRole('status')).toHaveTextContent('正在定位消息')
      await act(async () => { app.navigate('/chat?user=kesepain&session=s2') })
    } finally {
      releasePage()
    }
    await screen.findByText('另一个空间')
    await waitFor(() => expect(app.client.getQueryState(
      ['history', 'kesepain', 's1', 'page', 3],
    )?.status).toBe('success'))
    expect(document.querySelector('.chat-scroll [data-user-message-id="history_card_s1_1_user"]')).toBeNull()
    expect(screen.queryByText(/消息定位失败/)).not.toBeInTheDocument()
    expect(targetRequests).toBe(2)
  })

  it('长任务结束切回末页历史后原始提问仍在，刷新页面后也只显示一次', async () => {
    const prompt = '长任务期间不能消失的原始提问'
    let committed = false
    const latest = cardHistory({
      user: 'kesepain', session_id: 's1',
      cards: [{
        card_id: 'long-final', integration_id: 'long', seq: 426, raw_kind: 'agent_text',
        raw_level: 'final', created_at: '2026-11-04T01:00:00Z',
        message: { role: 'assistant', content: '长任务最终结果' },
      }],
      integrations: [{
        integration_id: 'long', integration_number: 1, last_seq: 426,
        initial_card: {
          card_id: 'long-input', integration_id: 'long', seq: 1, raw_kind: 'user_text',
          raw_level: 'initial', created_at: '2026-11-04T00:00:00Z',
          message: { role: 'user', content: prompt, integration_number: 1 },
        },
      }],
      pagination: { first_seq: 426, last_seq: 426, total_cards: 426, integration_count: 1,
        first_integration_number: 1, has_more_before: true, next_before: 426 },
    })
    server.use(http.get('/api/users/kesepain/sessions/s1/history', () => (
      HttpResponse.json(committed ? latest : cardHistory({ user: 'kesepain', session_id: 's1' }))
    )))
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      committed = true
      return new Response([
        'event: text_delta\ndata: {"type":"text_delta","content":"长任务最终结果"}\n\n',
        'event: done\ndata: {"type":"done","metadata":{"committed":true,"status":"completed"}}\n\n',
      ].join(''), { headers: { 'Content-Type': 'text/event-stream' } })
    }))
    const app = renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' })
    await waitFor(() => expect(app.client.getQueryData(['history', 'kesepain', 's1'])).toBeDefined())
    fireEvent.change(composer, { target: { value: prompt } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(document.querySelector('[data-user-message-id="history_long-input_user"]')).not.toBeNull())
    expect(screen.getAllByText(prompt)).toHaveLength(1)
    expect(screen.getByText('长任务最终结果')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '重试智能体回复' })).toBeEnabled()
    await act(async () => { await app.client.invalidateQueries({ queryKey: ['history', 'kesepain', 's1'] }) })
    expect(screen.getAllByText(prompt)).toHaveLength(1)
    expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument()
  })

  it('加载更早卡片保留工具状态和阅读位置，下一页预取不改变已显示页数', async () => {
    let releasePage!: () => void
    const pageGate = new Promise<void>((resolve) => { releasePage = resolve })
    const requestedBefore: Array<string | null> = []
    server.use(http.get('/api/users/kesepain/sessions/s1/history', async ({ request }) => {
      const before = new URL(request.url).searchParams.get('before')
      requestedBefore.push(before)
      if (before) await pageGate
      return HttpResponse.json(cardHistory({
        user: 'kesepain', session_id: 's1',
        messages: [{ role: 'user', content: before ? '更早的问题' : '当前问题' },
          { role: 'assistant', content: before ? '更早的结果' : '当前结果' }],
        integrations: [{ integration_number: before ? 1 : 2 }],
        integration_traces: before ? [] : [{ integration_number: 2, tools: [
          { call_id: 'read-current', name: 'file', arguments_text: '{"path":"current.md"}', result_text: '工具结果' },
        ] }],
        pagination: { first_seq: before ? 21 : 41, last_seq: before ? 40 : 60,
          first_integration_number: before ? 1 : 2, integration_count: 2,
          has_more_before: true, next_before: before ? 21 : 41 },
      }))
    }))
    const app = renderApp('/chat?user=kesepain&session=s1')
    const body = (await screen.findByText('当前结果')).closest('.msg-body')!
    const scroll = document.querySelector<HTMLDivElement>('.chat-scroll')!
    let height = 2000
    Object.defineProperties(scroll, {
      scrollHeight: { get: () => height },
      clientHeight: { get: () => 500 },
    })
    const process = body.querySelector<HTMLDivElement>('.assistant-processing')!
    expect(process.hidden).toBe(true)
    const toggle = screen.getByRole('button', { name: '展开处理过程' })
    fireEvent.click(toggle)
    expect(process.hidden).toBe(false)
    expect(screen.getByText('继续跟随最新回复')).toBeVisible()
    const tool = process.querySelector<HTMLButtonElement>('.tool-call-head')!
    fireEvent.click(tool)
    scroll.scrollTop = 300
    fireEvent.scroll(scroll)
    scroll.scrollTop = 100
    fireEvent.scroll(scroll)
    await waitFor(() => expect(requestedBefore).toContain('41'))
    // Keep reading during the request: restore from this position, not 100.
    scroll.scrollTop = 60
    fireEvent.scroll(scroll)
    height = 2600
    releasePage()
    await screen.findByText('更早的问题')
    expect(scroll.scrollTop).toBe(660)
    expect(body).toContainElement(process)
    expect(process.querySelector('.tool-call-head')).toBe(tool)
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(tool).toHaveAttribute('aria-expanded', 'true')
    fireEvent.scroll(scroll)
    await waitFor(() => expect(requestedBefore.filter(Boolean)).toEqual(['41', '21']))
    expect(app.client.getQueryData<{ pages: unknown[] }>(
      ['history', 'kesepain', 's1'],
    )?.pages).toHaveLength(2)
    expect(scroll.scrollTop).toBe(660)
  })

  it('用户消息优先显示当前用户头像并在加载失败时回退图标', async () => {
    server.use(http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
      user: 'kesepain', source: 'web', session_id: 's1',
      messages: [
        { role: 'user', content: '头像显示测试' },
        { role: 'assistant', content: '收到' },
      ],
      integrations: [], integration_traces: [],
    }))))
    renderApp('/chat?user=kesepain&session=s1')

    expect(await screen.findByText('头像显示测试')).toBeInTheDocument()
    const avatar = document.querySelector<HTMLImageElement>('.msg.is-user .user-message-avatar img')
    expect(avatar?.getAttribute('src')).toBe('/api/users/kesepain/avatar?v=0')
    const avatarFrame = screen.getByRole('img', { name: 'kesepain头像' })
    expect(avatarFrame.parentElement).toHaveClass('msg', 'is-user')
    expect(avatarFrame.nextElementSibling).toHaveClass('msg-body')
    const agentAvatar = document.querySelector('.msg.is-assistant > .msg-avatar')
    expect(agentAvatar?.querySelector('.kemo-logo')).not.toBeNull()
    expect(agentAvatar?.nextElementSibling).toHaveClass('msg-body')
    expect(document.querySelector('.chat-stream .msg-head')).not.toBeInTheDocument()
    fireEvent.error(avatar!)
    expect(document.querySelector('.msg.is-user .user-message-avatar img')).not.toBeInTheDocument()
    expect(document.querySelector('.msg.is-user .user-message-avatar svg')).toBeInTheDocument()
  })

  it('对话运行期间同时锁定配置页与侧栏的用户切换', async () => {
    let releaseChat!: () => void
    let markChatStarted!: () => void
    let chatSignal: AbortSignal | undefined
    const chatGate = new Promise<void>((resolve) => { releaseChat = resolve })
    const chatStarted = new Promise<void>((resolve) => { markChatStarted = resolve })
    const interceptedFetch = globalThis.fetch
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      chatSignal = init?.signal || undefined
      markChatStarted()
      await chatGate
      return new Response('event: done\ndata: {"type":"done"}\n\n', { headers: { 'Content-Type': 'text/event-stream' } })
    })
    renderApp('/chat?user=kesepain')

    await screen.findByText(/kemo-agent 已就绪/)
    fireEvent.change(screen.getByRole('textbox', { name: '消息内容' }), { target: { value: '保持运行' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await screen.findByRole('button', { name: '停止生成' })
    await chatStarted

    fireEvent.click(screen.getByRole('link', { name: /^配置$/ }))
    fireEvent.click(await screen.findByRole('button', { name: '用户切换' }))
    const userRow = await screen.findByRole('button', { name: '切换到用户 reviewer' })
    expect(userRow).toBeDisabled()
    expect(screen.getByText('对话运行中，暂不可切换')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '切换当前用户' }))
    expect(screen.getByRole('menuitem', { name: /reviewer/ })).toBeDisabled()

    fireEvent.click(screen.getByRole('link', { name: /^对话$/ }))
    fireEvent.click(await screen.findByRole('button', { name: '停止生成' }))
    const stoppingButton = await screen.findByRole('button', { name: '正在停止' })
    expect(stoppingButton).toBeDisabled()
    expect(stoppingButton).toHaveTextContent('正在停止')
    expect(chatSignal?.aborted).toBe(false)

    releaseChat()
    await waitFor(() => expect(screen.queryByRole('button', { name: /^(停止生成|正在停止)$/ })).not.toBeInTheDocument())
    fireEvent.click(screen.getByRole('link', { name: /^配置$/ }))
    fireEvent.click(await screen.findByRole('button', { name: '用户切换' }))
    expect(await screen.findByRole('button', { name: '切换到用户 reviewer' })).toBeEnabled()
  })

  it('取消响应晚于 SSE 终态时不会重新锁死发送按钮', async () => {
    let firstStreamController!: ReadableStreamDefaultController<Uint8Array>
    let releaseCancel!: () => void
    let markCancelStarted!: () => void
    const cancelGate = new Promise<void>((resolve) => { releaseCancel = resolve })
    const cancelStarted = new Promise<void>((resolve) => { markCancelStarted = resolve })
    let chatRequests = 0
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      chatRequests += 1
      if (chatRequests === 1) {
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) { firstStreamController = controller },
        }), { headers: { 'Content-Type': 'text/event-stream' } })
      }
      return new Response(
        'event: done\ndata: {"type":"done","metadata":{"committed":true,"status":"completed"}}\n\n',
        { headers: { 'Content-Type': 'text/event-stream' } },
      )
    }))
    server.use(
      http.post('/api/runs/:runId/cancel', async () => {
        markCancelStarted()
        await cancelGate
        return HttpResponse.json({
          user: 'kesepain', session_id: 's1', status: 'stopping',
        })
      }),
    )

    renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(composer, { target: { value: '开始长任务' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(chatRequests).toBe(1))
    const thought = '先分析仍在运行的长任务'
    firstStreamController.enqueue(new TextEncoder().encode(
      `event: reasoning_delta\ndata: ${JSON.stringify({ type: 'reasoning_delta', content: thought })}\n\n`,
    ))
    await waitFor(() => expect(document.querySelector('.trace-body .stream-text-reveal')).not.toBeNull())
    fireEvent.click(await screen.findByRole('button', { name: '停止生成' }))
    await cancelStarted
    expect(document.querySelector('.trace-body pre')?.textContent).toBe(thought)
    expect(document.querySelector('.trace-body .stream-text-reveal')).toBeNull()

    firstStreamController.enqueue(new TextEncoder().encode(
      'event: done\ndata: {"type":"done","metadata":{"committed":false,"status":"cancelled","cancelled":true}}\n\n',
    ))
    firstStreamController.close()
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument())

    releaseCancel()
    await waitFor(() => expect(screen.queryByRole('button', { name: '正在停止…' })).not.toBeInTheDocument())
    fireEvent.change(composer, { target: { value: '暂停后继续发送' } })
    const sendButton = screen.getByRole('button', { name: '发送' })
    expect(sendButton).toBeEnabled()
    fireEvent.click(sendButton)
    await waitFor(() => expect(chatRequests).toBe(2))
  })

  it('不同会话并行运行时保留各自的停止控制器', async () => {
    const encoder = new TextEncoder()
    const streamControllers = new Map<string, ReadableStreamDefaultController<Uint8Array>>()
    const requestSignals = new Map<string, AbortSignal | null | undefined>()
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      const body = JSON.parse(String(init?.body || '{}')) as { session_id?: string }
      const sessionId = String(body.session_id || '')
      requestSignals.set(sessionId, init?.signal)
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          streamControllers.set(sessionId, controller)
          init?.signal?.addEventListener('abort', () => {
            try {
              controller.error(new DOMException('Aborted', 'AbortError'))
            } catch {
              // The stream may already have been closed by the test cleanup.
            }
          }, { once: true })
        },
      })
      return new Response(stream, { headers: { 'Content-Type': 'text/event-stream' } })
    }))
    server.use(
      http.get('/api/users/kesepain/sessions', () => HttpResponse.json({
        user: 'kesepain', source: 'web', sessions: [session('s1', '会话 A', 1), session('s2', '会话 B', 2)],
      })),
      http.get('/api/users/kesepain/sessions/:sessionId/history', ({ params }) => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: params.sessionId,
        messages: [], integrations: [], integration_traces: [],
      }))),
    )

    const app = renderApp('/chat?user=kesepain&session=s1')
    const firstInput = await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(firstInput, { target: { value: '会话 A 运行' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await screen.findByRole('button', { name: '停止生成' })
    await waitFor(() => expect(requestSignals.has('s1')).toBe(true))

    app.navigate('/chat?user=kesepain&session=s2')
    await screen.findByRole('textbox', { name: '消息内容' })
    expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument()

    fireEvent.change(screen.getByRole('textbox', { name: '消息内容' }), { target: { value: '会话 B 运行' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(requestSignals.has('s2')).toBe(true))
    expect(screen.getByRole('button', { name: '停止生成' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '停止生成' }))
    streamControllers.get('s2')?.enqueue(encoder.encode('event: done\ndata: {"type":"done","metadata":{"committed":false,"status":"cancelled","cancelled":true}}\n\n'))
    streamControllers.get('s2')?.close()
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument())

    app.navigate('/chat?user=kesepain&session=s1')
    await waitFor(() => expect(screen.getByRole('button', { name: '停止生成' })).toBeInTheDocument())
    streamControllers.get('s1')?.enqueue(encoder.encode('event: done\ndata: {"type":"done"}\n\n'))
    streamControllers.get('s1')?.close()
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument())
  })

  it.each(['text_delta', 'reasoning_delta'] as const)('切换页面后继续接收流式事件，返回只对新字做动效（%s）', async (type) => {
    let streamController!: ReadableStreamDefaultController<Uint8Array>
    let markChatStarted!: () => void
    const chatStarted = new Promise<void>((resolve) => { markChatStarted = resolve })
    const encoder = new TextEncoder()
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          streamController = controller
          markChatStarted()
        },
      })
      return new Response(stream, { headers: { 'Content-Type': 'text/event-stream' } })
    }))

    const first = '切页后仍然可见'
    const next = '新字继续'
    const emit = (content: string) => streamController.enqueue(encoder.encode(
      `event: ${type}\ndata: ${JSON.stringify({ type, content })}\n\n`,
    ))
    const matcher = type === 'text_delta' ? assistantText : reasoningText
    let receivedOffscreen = false
    function SettingsProbe() {
      const { chatRuns } = useOutletContext<ShellOutletContext>()
      receivedOffscreen = Object.values(chatRuns).some(run => run.items.some(item =>
        (item.kind === 'reasoning' || item.kind === 'message' && item.role === 'assistant') && item.content === first))
      return <SettingsPage />
    }
    renderApp('/chat?user=kesepain&session=s1', <ChatPage />, <SettingsProbe />)
    await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(screen.getByRole('textbox', { name: '消息内容' }), { target: { value: '跨页面运行测试' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await chatStarted

    fireEvent.click(screen.getByRole('link', { name: /^配置$/ }))
    await screen.findByRole('heading', { name: '配置' })
    emit(first)
    await waitFor(() => expect(receivedOffscreen).toBe(true))

    fireEvent.click(screen.getByRole('link', { name: /^对话$/ }))
    expect(await screen.findByText('跨页面运行测试')).toBeInTheDocument()
    const resumed = await screen.findByText(matcher(first))
    expect(resumed.querySelector('.stream-text-reveal')).toBeNull()
    expect(screen.getByRole('button', { name: '停止生成' })).toBeInTheDocument()

    emit(next)
    const updated = await screen.findByText(matcher(first + next))
    expect(Array.from(updated.querySelectorAll('.stream-text-reveal'), node => node.textContent).join('')).toBe(next)

    streamController.enqueue(encoder.encode('event: done\ndata: {"type":"done"}\n\n'))
    streamController.close()
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument())
  })

  it('首轮运行期间立即绑定空白空间，切页不丢流式事件与后台完成结果', async () => {
    let streamController!: ReadableStreamDefaultController<Uint8Array>
    let requestSignal: AbortSignal | null | undefined
    const sentSessionIds: string[] = []
    let committed = false
    const encoder = new TextEncoder()
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      // Record first, assert after the wait: a throw inside the mock would
      // surface as an unexplained zero request count on slow runners.
      sentSessionIds.push(String(JSON.parse(String(init?.body)).session_id))
      requestSignal = init?.signal
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) { streamController = controller },
      }), { headers: { 'Content-Type': 'text/event-stream' } })
    }))
    server.use(
      http.get('/api/users/kesepain/sessions/active', () => HttpResponse.json({
        user: 'kesepain', created: true, session: { ...session('web_first_run', '', 0), state: 'open' },
      })),
      http.get('/api/users/kesepain/sessions', () => HttpResponse.json({
        user: 'kesepain', source: 'web', sessions: [],
      })),
      http.get('/api/users/kesepain/sessions/web_first_run/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 'web_first_run',
        messages: committed
          ? [{ role: 'user', content: '首轮跨页任务' }, { role: 'assistant', content: '首轮后台完成' }] : [],
        integrations: [], integration_traces: [],
      }))),
    )
    const app = renderApp('/chat?user=kesepain')
    const input = await screen.findByRole('textbox', { name: '消息内容' })
    // The restore effect binds the blank space asynchronously. Sending before
    // it lands would create a different session, so wait for the binding first.
    await waitFor(() => expect(app.getSearch()).toBe('?user=kesepain&session=web_first_run'))
    fireEvent.change(input, { target: { value: '首轮跨页任务' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(sentSessionIds).toEqual(['web_first_run']))
    expect(app.getSearch()).toBe('?user=kesepain&session=web_first_run')
    fireEvent.click(screen.getByRole('link', { name: '配置' }))
    await screen.findByRole('heading', { name: '配置' })
    expect(app.getSearch()).toBe('?user=kesepain&session=web_first_run')
    streamController.enqueue(encoder.encode('event: text_delta\ndata: {"type":"text_delta","content":"首轮后台完成"}\n\n'))
    committed = true
    streamController.enqueue(encoder.encode('event: done\ndata: {"type":"done","metadata":{"committed":true}}\n\n'))
    streamController.close()
    fireEvent.click(screen.getByRole('link', { name: '对话' }))
    expect(await screen.findByText('首轮后台完成')).toBeInTheDocument()
    expect(requestSignal?.aborted).toBe(false)
    expect(sentSessionIds).toEqual(['web_first_run'])
    expect(app.getSearch()).toBe('?user=kesepain&session=web_first_run')
  })

  it('从 URL 恢复用户与会话并加载历史空状态', async () => {
    vi.stubGlobal('innerWidth', 1366)
    renderApp('/chat?user=kesepain&session=s1')
    await waitFor(() => expect(screen.getAllByText('s1').length).toBeGreaterThan(0))
    expect((await screen.findAllByText('kemo-agent')).length).toBeGreaterThan(0)
  })

  it('租约 404 后只探查原 ID 历史，确认未预留才解绑', async () => {
    let historyRequests = 0
    const restores = vi.fn(() => HttpResponse.json({ session: { session_id: 'other' } }))
    server.use(
      http.get('/api/users/kesepain/sessions', () => HttpResponse.json({ user: 'kesepain', source: 'web', sessions: [] })),
      http.get('/api/users/kesepain/sessions/active', restores),
      http.post('/api/users/kesepain/sessions/web_uncommitted/lease', () => (
        HttpResponse.json({ error: { code: 'not_found', message: '未预留的会话不存在' } }, { status: 404 })
      )),
      http.get('/api/users/kesepain/sessions/web_uncommitted/history', () => {
        historyRequests += 1
        return HttpResponse.json({ error: { code: 'not_found', message: '未预留的会话不存在' } }, { status: 404 })
      }),
    )
    const app = renderApp('/chat?user=kesepain&session=web_uncommitted')
    await screen.findByText(/此对话已被清理或删除/)
    await waitFor(() => expect(new URLSearchParams(app.getSearch()).has('session')).toBe(false))
    expect(historyRequests).toBe(1)
    expect(restores).not.toHaveBeenCalled()
  })

  it('首轮提交在会话列表延迟刷新时不会回退欢迎页', async () => {
    let committedSessionId = ''
    let sessionRequests = 0
    let chatRequests = 0
    const interceptedFetch = globalThis.fetch
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      chatRequests += 1
      const body = JSON.parse(String(init?.body)) as { session_id: string }
      committedSessionId = body.session_id
      return new Response(
        'event: text_delta\ndata: {"type":"text_delta","content":"流式回复"}\n\n'
        + 'event: done\ndata: {"type":"done"}\n\n',
        { headers: { 'Content-Type': 'text/event-stream' } },
      )
    })
    server.use(
      http.get('/api/users/kesepain/sessions/active', () => HttpResponse.json({
        user: 'kesepain', created: true, session: { ...session('web_first_test', '', 0), state: 'open' },
      })),
      http.get('/api/users/kesepain/sessions', async () => {
        sessionRequests += 1
        if (committedSessionId) await delay(120)
        return HttpResponse.json({
          user: 'kesepain',
          source: 'web',
          sessions: committedSessionId ? [session(committedSessionId, '首轮会话', 1)] : [],
        })
      }),
      http.get('/api/users/kesepain/sessions/:sessionId/history', ({ params }) => HttpResponse.json(cardHistory({
        user: 'kesepain',
        source: 'web',
        session_id: params.sessionId,
        messages: committedSessionId ? [
          { role: 'user', content: '首轮测试', integration_number: 1 },
          { role: 'assistant', content: '历史回复', integration_number: 1 },
        ] : [],
        integrations: [],
        integration_traces: [],
      }))),
    )
    const { getSearch } = renderApp('/chat?user=kesepain')
    const welcomeText = /kemo-agent 已就绪/
    await screen.findByText(welcomeText)
    fireEvent.change(screen.getByRole('textbox', { name: '消息内容' }), { target: { value: '首轮测试' } })
    const sendButton = screen.getByRole('button', { name: '发送' })
    await waitFor(() => expect(sendButton).toBeEnabled())
    fireEvent.click(sendButton)
    await waitFor(() => expect(screen.queryByText(welcomeText)).not.toBeInTheDocument())

    let welcomeReappeared = false
    const observer = new MutationObserver(() => {
      if (screen.queryByText(welcomeText)) welcomeReappeared = true
    })
    observer.observe(document.body, { childList: true, subtree: true })
    await waitFor(() => expect(chatRequests).toBe(1), { timeout: 2_000 })
    await waitFor(() => expect(committedSessionId).toMatch(/^web_/), { timeout: 2_000 })
    await waitFor(() => expect(sessionRequests).toBeGreaterThanOrEqual(2), { timeout: 2_000 })
    await waitFor(() => expect(getSearch()).toContain('session=web_'), { timeout: 2_000 })
    expect(await screen.findByText('历史回复', undefined, { timeout: 5_000 })).toBeInTheDocument()
    observer.disconnect()

    expect(welcomeReappeared).toBe(false)
    expect(sessionRequests).toBeGreaterThanOrEqual(2)
  }, 15_000)

  it('顶部栏包含上下文窗口、字号、主题和运行状态控件', async () => {
    vi.stubGlobal('innerWidth', 1366)
    renderApp('/chat')
    await waitFor(() => expect(screen.getAllByText('kesepain').length).toBeGreaterThan(0))
    expect(screen.getAllByTitle('查看上下文与运行状态').length).toBeGreaterThan(0)
    expect(screen.getAllByTitle('界面比例').length).toBeGreaterThan(0)
    expect(screen.getByTitle('切换主题')).toBeInTheDocument()
    expect(screen.getByTitle('运行诊断')).toBeInTheDocument()
    expect(screen.getByTitle('搜索历史对话')).toBeInTheDocument()
    expect(await screen.findByTitle('模型与思考档位')).toBeInTheDocument()
  })

  it('历史统计兼容旧失败轮次并显示新失败轮次的实测耗时', async () => {
    server.use(http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
      user: 'kesepain', session_id: 's1',
      messages: [
        { role: 'user', content: '旧请求', integration_number: 1 },
        { role: 'user', content: '新请求', integration_number: 2 },
      ],
      integrations: [
        { integration_number: 1, status: 'failed', elapsed_ms: 0 },
        { integration_number: 2, status: 'failed', elapsed_ms: 125 },
      ],
    }))))
    renderApp('/chat?user=kesepain&session=s1')
    const old = await screen.findByRole('group', { name: '第 1 轮运行统计' })
    const current = await screen.findByRole('group', { name: '第 2 轮运行统计' })
    expect(within(old).getByText('0 ms')).toBeInTheDocument()
    expect(within(current).getByText('125 ms')).toBeInTheDocument()
  })

  it('文件历史只展示当前对话的来源与输出文件', async () => {
    server.use(http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
      user: 'kesepain', source: 'web', session_id: 's1',
      messages: [{
        role: 'user',
        content: '查看附件',
        attachments: [{
          asset_id: 'source-1', name: '输入图片.png', media_kind: 'image', mime_type: 'image/png',
          size: 1024, checksum_sha256: 'a'.repeat(64), scope: 'file_upload',
          relative_path: 'uploads/input.png', available: true,
        }],
      }],
      integrations: [{
        integration_number: 1, usage: {}, elapsed_ms: 1, tool_calls: 0, guidance: [],
        artifacts: [{
          asset_id: 'output-1', type: 'file', name: '结果报告.pdf', scope: 'download',
          path: 'artifacts/result.pdf', project_path: '', mime_type: 'application/pdf',
          size: 2048, checksum_sha256: 'b'.repeat(64),
        }],
      }],
      integration_traces: [],
    }))))
    renderApp('/chat?user=kesepain&session=s1')
    const trigger = await screen.findByRole('button', { name: '当前对话文件历史' })
    fireEvent.click(trigger)
    const panel = await screen.findByRole('region', { name: '当前对话文件历史' })
    expect(panel).toHaveTextContent('相关文件')
    expect(panel).not.toHaveTextContent('只显示与此对话空间关联的文件')
    expect(await within(panel).findByText('输入图片.png')).toBeInTheDocument()
    expect(within(panel).getByText('结果报告.pdf')).toBeInTheDocument()
    expect(within(panel).getByText('来源')).toBeInTheDocument()
    expect(within(panel).getByText('输出内容')).toBeInTheDocument()
    expect(panel.querySelectorAll('a[download]')).toHaveLength(2)
    fireEvent.click(within(panel).getByRole('button', { name: '引用 输入图片.png' }))
    expect(await screen.findByRole('listitem', { name: '待发送附件：输入图片.png' })).toBeInTheDocument()
  })

  it.each(['chat', 'kemo'])('输入框模型切换使用 %s 对应目录，保存后同步顶栏与思考能力且保留草稿', async (protocol) => {
    let model = 'original-model'
    let savedChanges: unknown
    let catalogRequests = 0
    let chatRequests = 0
    let releasePatch!: () => void
    let releaseCapabilities!: () => void
    const patchPending = new Promise<void>(resolve => { releasePatch = resolve })
    const capabilityPending = new Promise<void>(resolve => { releaseCapabilities = resolve })
    const capabilityModels: string[] = []
    server.use(
      http.get('/api/users/kesepain/overview', () => HttpResponse.json({
        user: 'kesepain', session_id: 's1',
        context: { usage: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 }, limit: 120000, percent: 0, integration_count: 2, round_limit: 30 },
        provider: { type: protocol, model, base_url: 'https://provider.test/v1', reasoning_effort: 'medium', configured: true, stream: true, timeout: 120, credential_source: 'environment' },
        counts: { sessions: 1, knowledge_documents: 0, enabled_tools: 0, enabled_agents: 0, active_tasks: 0 },
        context_window: {
          tokens: { total_tokens: 0, capacity_tokens: 120000, percent: 0, source: 'unavailable' },
          conversation: { foreground_rounds: 2, archived_rounds: 0, integration_count: 2 },
          tasks: { active_plans: 0, waiting_crons: 0 }, capabilities: { tools_enabled: 0, tools_disabled: 0, agents_enabled: 0 },
          knowledge: { enabled: 0, disabled: 0 }, messages: { connected: 0 }, integrations: { expands: 0, senses: 0 },
        },
        runtime_host: { state: 'unmanaged', components: {} }, activities: [], active_plan: null,
      })),
      http.get(`/api/users/kesepain/provider/${protocol === 'chat' ? 'chat-models' : 'models'}`, () => {
        catalogRequests += 1
        return HttpResponse.json({ protocol, data: [
          { id: 'original-model', owned_by: 'vendor', provider_id: 'vendor', task: 'llm' },
          { id: 'next-model', owned_by: 'vendor', provider_id: 'vendor', task: 'llm' },
        ] })
      }),
      http.get('/api/users/kesepain/provider/model-capabilities', async ({ request }) => {
        const selected = new URL(request.url).searchParams.get('model') || ''
        capabilityModels.push(selected)
        if (selected === 'next-model') await capabilityPending
        return HttpResponse.json({
          capabilities: {
            reasoning: { supported: true, efforts: ['low', 'medium', 'high'] },
            extensions: {},
          },
        })
      }),
      http.patch('/api/users/kesepain/config', async ({ request }) => {
        savedChanges = (await request.json() as { changes: unknown }).changes
        model = 'next-model'
        await patchPending
        return HttpResponse.json({ user: 'kesepain', config: { provider: { model } }, redacted_paths: [], updated: true })
      }),
      http.post('/api/chat', () => { chatRequests++; return HttpResponse.json({}, { status: 500 }) }),
    )
    const app = renderApp('/chat?user=kesepain&session=s1')
    await waitFor(() => expect(screen.getByRole('button', { name: '输入框切换模型' })).toBeEnabled())
    const trigger = screen.getByRole('button', { name: '输入框切换模型' })
    const textarea = screen.getByRole('textbox', { name: '消息内容' })
    fireEvent.change(textarea, { target: { value: '保留待发送草稿' } })
    expect(catalogRequests).toBe(0)
    fireEvent.click(trigger)
    fireEvent.click(await screen.findByRole('option', { name: 'next-model vendor' }))
    try {
      expect(screen.queryByRole('dialog', { name: '切换对话模型' })).not.toBeInTheDocument()
      expect(screen.getByText('正在切换到 next-model')).toBeVisible()
      await waitFor(() => expect(model).toBe('next-model')) // The write reached the server, but the ACK is still held.
      expect(trigger).toBeDisabled()
      expect(trigger).toHaveTextContent('original-model')
      expect(screen.getByTitle('模型与思考档位')).toHaveTextContent('original-model')
      expect(screen.getByRole('combobox', { name: '输入框思考档位' })).toBeDisabled()
      fireEvent.click(screen.getByRole('button', { name: '发送' }))
      expect(await screen.findByText('请等待 Provider 配置保存后再发送。')).toBeVisible()
      expect(chatRequests).toBe(0)
      releasePatch()
      await waitFor(() => expect(trigger).toHaveTextContent('next-model'))
      await waitFor(() => expect(trigger).toBeEnabled())
      expect(screen.getByTitle('模型与思考档位')).toHaveTextContent('next-model')
      expect(textarea).toHaveValue('保留待发送草稿')
      expect(savedChanges).toEqual({ provider: { model: 'next-model' } })
      expect(app.getPathname()).toBe('/chat')
      expect(app.getSearch()).toBe('?user=kesepain&session=s1')
      expect(catalogRequests).toBe(1)
      if (protocol === 'kemo') await waitFor(() => expect(capabilityModels).toContain('next-model'))
      else expect(capabilityModels).toHaveLength(0)
    } finally { releasePatch(); releaseCapabilities() }
  })

  it('输入框直接展开档位气泡并保存，不跳配置页', async () => {
    let savedChanges: unknown
    server.use(http.patch('/api/users/kesepain/config', async ({ request }) => {
      const body = await request.json() as { changes: unknown }
      savedChanges = body.changes
      return HttpResponse.json({ updated: true })
    }))
    const app = renderApp('/chat?user=kesepain&session=s1')
    await waitFor(() => expect(screen.getByRole('combobox', { name: '输入框思考档位' })).toBeEnabled())
    const trigger = screen.getByRole('combobox', { name: '输入框思考档位' })
    fireEvent.click(trigger)
    expect(screen.getByRole('listbox', { name: '输入框思考档位选项' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('option', { name: /高.*深度推理/ }))
    await waitFor(() => expect(savedChanges).toEqual({ provider: { reasoning_effort: 'high' } }))
    expect(app.getPathname()).toBe('/chat')
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument()
  })

  it('输入框档位保存失败保留原值并显示错误，支持重试', async () => {
    server.use(http.patch('/api/users/kesepain/config', () => HttpResponse.json({ error: { message: '保存失败' } }, { status: 500 })))
    renderApp('/chat?user=kesepain&session=s1')
    await waitFor(() => expect(screen.getByRole('combobox', { name: '输入框思考档位' })).toBeEnabled())
    const trigger = screen.getByRole('combobox', { name: '输入框思考档位' })
    fireEvent.click(trigger)
    fireEvent.click(screen.getByRole('option', { name: /高.*深度推理/ }))
    expect(await screen.findByRole('alert')).toHaveTextContent('思考强度保存失败')
    expect(trigger).toHaveTextContent('中度')
    expect(trigger).toBeEnabled()
  })

  it('输入框档位气泡点击外部或 Escape 关闭，不发送保存请求', async () => {
    let patches = 0
    server.use(http.patch('/api/users/kesepain/config', () => { patches += 1; return HttpResponse.json({ updated: true }) }))
    renderApp('/chat?user=kesepain&session=s1')
    await waitFor(() => expect(screen.getByRole('combobox', { name: '输入框思考档位' })).toBeEnabled())
    const trigger = screen.getByRole('combobox', { name: '输入框思考档位' })
    fireEvent.click(trigger)
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
    fireEvent.keyDown(trigger, { key: 'ArrowDown' })
    expect(trigger).toHaveAttribute('aria-expanded', 'true')
    fireEvent.pointerDown(document.body)
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
    expect(patches).toBe(0)
  })

  it.each([
    ['max_input_tokens', 120000, '模型最大输入', 200000],
    ['context_window', 54000, '模型上下文窗口', 64000],
    ['configuration', 990000, '配置兜底', undefined],
  ] as const)('顶部模型弹层展示当前会话的上下文参数，输入来源为 %s', async (source, inputLimit, sourceLabel, modelWindow) => {
    const app = renderApp('/chat?user=kesepain&session=s1')
    const providerButton = await screen.findByTitle('模型与思考档位')
    await waitFor(() => expect(providerButton).toHaveTextContent('test-model'))
    const key = ['overview', 'kesepain', 's1']
    const original = app.client.getQueryData<OverviewResponse>(key)!
    const snapshot = {
      ...original.context_snapshot!,
      capacity_tokens: 1000000, total_tokens: 30000, percent: 3,
      input_limit_source: source, input_limit_tokens: inputLimit,
      context_window_tokens: modelWindow ?? 1000000,
      context_window_source: modelWindow ? 'model' as const : 'configuration' as const,
      compression_threshold: inputLimit * .8, compression_ratio: .3,
      compression_target_tokens: 9000, output_reserve_tokens: 10000,
      request_output_limit_tokens: 384000, capability_unknown: source === 'configuration',
    }
    server.use(http.get('/api/users/kesepain/overview', () => HttpResponse.json({
      ...original, context_snapshot: snapshot,
    })))
    await act(async () => { await app.client.refetchQueries({ queryKey: key }) })
    fireEvent.click(providerButton)
    const dialog = screen.getByRole('dialog', { name: '模型与上下文' })
    const metric = (label: string) => within(dialog).getByText(label, { selector: 'dt' }).parentElement
    expect(metric('上下文窗口')).toHaveTextContent('1,000,000')
    expect(metric('有效输入上限')).toHaveTextContent(inputLimit.toLocaleString('zh-CN'))
    expect(metric('有效输入上限')).toHaveTextContent(sourceLabel)
    expect(metric('自动压缩阈值')).toHaveTextContent((inputLimit * .8).toLocaleString('zh-CN'))
    expect(metric('自动压缩阈值')).toHaveTextContent('80%')
    expect(metric('历史压缩目标')).toHaveTextContent('9,000')
    expect(metric('历史压缩目标')).toHaveTextContent('30%')
    expect(metric('模型声明窗口')).toHaveTextContent(modelWindow ? modelWindow.toLocaleString('zh-CN') : '未声明')
    expect(metric('最低输出预留')).toHaveTextContent('10,000')
    expect(metric('可用输出上限')).toHaveTextContent('384,000')
    if (source === 'configuration') expect(dialog).toHaveTextContent('模型容量未知')
    expect(within(dialog).getByRole('progressbar')).toHaveAttribute('aria-valuenow', String(Math.round(30000 * 100 / inputLimit)))

    snapshot.total_tokens = inputLimit * .9
    snapshot.compression_target_tokens = 12000
    await act(async () => { await app.client.refetchQueries({ queryKey: key }) })
    await waitFor(() => expect(metric('历史压缩目标')).toHaveTextContent('12,000'))
    expect(within(dialog).getByRole('progressbar')).toHaveAttribute('aria-valuenow', '90')
    expect(dialog).toHaveTextContent('已到压缩阈值')
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('dialog', { name: '模型与上下文' })).not.toBeInTheDocument()
  })

  it('顶栏、上下文抽屉和输入框按同一声明来源切换窗口与占用率', async () => {
    const app = renderApp('/chat?user=kesepain&session=s1')
    const key = ['overview', 'kesepain', 's1']
    const status = screen.getByTitle('查看上下文与运行状态')
    await waitFor(() => expect(status).toHaveTextContent('22.4K / 120K'))
    const overview = app.client.getQueryData<OverviewResponse>(key)!
    for (const [window, input, denominator, percent, label] of [
      [null, 272000, '272K', '19.8%', '输入预算 · 总窗口未声明'],
      [200000, 120000, '200K', '26.9%', '模型声明窗口'],
      [64000, null, '64K', '84%', '模型声明窗口'],
      [null, null, '1M', '5.4%', '配置兜底'],
    ] as const) {
      const snapshot: OverviewResponse['context_snapshot'] = {
        ...overview.context_snapshot, total_tokens: 53740, capacity_tokens: 1000000, percent: 5.374,
        context_window_source: window ? 'model' : 'configuration', context_window_tokens: window ?? 1000000,
        input_limit_source: input ? 'max_input_tokens' : window ? 'context_window' : 'configuration',
        input_limit_tokens: input ?? (window ?? 1000000) - 10000,
      }
      server.use(http.get('/api/users/kesepain/overview', () => HttpResponse.json({ ...overview, context_snapshot: snapshot })))
      await act(async () => { await app.client.refetchQueries({ queryKey: key, exact: true }) })
      await waitFor(() => expect(status).toHaveTextContent(`53.7K / ${denominator}`))
      expect(status).toHaveTextContent(percent)
      const composer = screen.getByRole('button', { name: '查看上下文用量' })
      expect(composer.title).toContain(`${percent} · ~53.7K / ${denominator}`)
      fireEvent.click(status)
      const metric = screen.getByText('容量上限').closest('.context-metric')
      expect(metric).toHaveTextContent(denominator)
      expect(metric).toHaveTextContent(label)
      if (input === 272000) expect(document.querySelector('.context-capacity')).toHaveTextContent('19.76%')
      fireEvent.keyDown(document, { key: 'Escape' })
    }
  })

  it('顶部模型弹层在运行参数不可用时不展示旧阈值或虚构默认值', async () => {
    const app = renderApp('/chat?user=kesepain&session=s1')
    const providerButton = await screen.findByTitle('模型与思考档位')
    await waitFor(() => expect(providerButton).toHaveTextContent('test-model'))
    const key = ['overview', 'kesepain', 's1']
    const original = app.client.getQueryData<OverviewResponse>(key)!
    server.use(http.get('/api/users/kesepain/overview', () => HttpResponse.json({
      ...original, context_snapshot: {
        ...original.context_snapshot!, available: false,
        input_limit_tokens: 120000, compression_threshold: 96000, compression_ratio: .3,
      },
    })))
    await act(async () => { await app.client.refetchQueries({ queryKey: key }) })
    fireEvent.click(providerButton)
    const dialog = screen.getByRole('dialog', { name: '模型与上下文' })
    expect(screen.getByTitle('查看上下文与运行状态')).toHaveTextContent('暂不可用')
    expect(dialog).toHaveTextContent('上下文参数暂不可用')
    expect(within(dialog).queryByRole('progressbar')).not.toBeInTheDocument()
    expect(within(dialog).getByText('自动压缩阈值', { selector: 'dt' }).parentElement?.querySelector('dd')).toHaveTextContent('—')
    fireEvent.click(within(dialog).getByRole('button', { name: '关闭模型与上下文' }))
    expect(screen.queryByRole('dialog', { name: '模型与上下文' })).not.toBeInTheDocument()
  })

  it('顶部模型气泡可单独保存思考强度', async () => {
    let savedChanges: Record<string, unknown> | undefined
    server.use(http.patch('/api/users/kesepain/config', async ({ request }) => {
      const body = await request.json() as { changes: Record<string, unknown> }
      savedChanges = body.changes
      return HttpResponse.json({ user: 'kesepain', config: body.changes, redacted_paths: [], updated: true })
    }))
    renderApp('/chat?user=kesepain&session=s1')
    const providerButton = await screen.findByTitle('模型与思考档位')
    await waitFor(() => expect(providerButton).toHaveTextContent('test-model'))
    fireEvent.click(providerButton)
    fireEvent.click(screen.getByRole('combobox', { name: '顶部模型思考强度' }))
    expect(screen.getByRole('listbox', { name: '顶部模型思考强度选项' }).parentElement).toBe(document.body)
    const option = screen.getByRole('option', { name: /高.*深度推理/ })
    fireEvent.pointerDown(option)
    fireEvent.mouseDown(option)
    expect(screen.getByRole('combobox', { name: '顶部模型思考强度' })).toBeInTheDocument()
    fireEvent.click(option)
    await waitFor(() => expect(savedChanges).toEqual({ provider: { reasoning_effort: 'high' } }))
  })

  it('模型能力晚于概览返回时刷新配置兜底，后续声明更新也会刷新且不会循环请求', async () => {
    const original = await fetch('/api/users/kesepain/overview?session_id=s1').then(response => response.json()) as OverviewResponse
    const declared = await fetch('/api/users/kesepain/provider/model-capabilities?model=test-model').then(response => response.json())
    let inputLimit = 600000
    let capabilityReady = false
    let overviewRequests = 0
    server.use(
      http.get('/api/users/kesepain/overview', () => {
        overviewRequests += 1
        return HttpResponse.json({
          ...original,
          context_snapshot: {
            ...original.context_snapshot, available: true,
            input_limit_source: capabilityReady ? 'max_input_tokens' : 'configuration',
            input_limit_tokens: capabilityReady ? inputLimit : 990000,
            compression_threshold: Math.floor((capabilityReady ? inputLimit : 990000) * .8),
          },
        })
      }),
      http.get('/api/users/kesepain/provider/model-capabilities', async () => {
        await delay(30)
        capabilityReady = true
        return HttpResponse.json({
          ...declared,
          capabilities: { ...declared.capabilities, limits: { context_window: 1000000, max_input_tokens: inputLimit } },
        })
      }),
    )
    const app = renderApp('/chat?user=kesepain&session=s1')
    const snapshot = () => app.client.getQueryData<OverviewResponse>(['overview', 'kesepain', 's1'])?.context_snapshot
    await waitFor(() => expect(snapshot()?.input_limit_tokens).toBe(600000))
    expect(snapshot()?.input_limit_source).toBe('max_input_tokens')
    expect(overviewRequests).toBe(2)
    inputLimit = 400000
    await act(async () => { await app.client.refetchQueries({ queryKey: ['provider-model-capabilities', 'kesepain', 'test-model'] }) })
    await waitFor(() => expect(snapshot()?.input_limit_tokens).toBe(400000))
    await act(async () => { await delay(50) })
    expect(overviewRequests).toBe(3)
  })

  it('同一模型从本地切换到 HTTPS 域名网关时重新读取能力，不复用旧网关参数', async () => {
    const original = await fetch('/api/users/kesepain/overview?session_id=s1').then(response => response.json()) as OverviewResponse
    const declared = await fetch('/api/users/kesepain/provider/model-capabilities?model=test-model').then(response => response.json())
    let baseUrl = original.provider.base_url
    let capabilityReady = false
    const capabilityRequests: string[] = []
    server.use(
      http.get('/api/users/kesepain/overview', () => HttpResponse.json({
        ...original,
        provider: { ...original.provider, base_url: baseUrl },
        context_snapshot: {
          ...original.context_snapshot, available: true,
          input_limit_tokens: capabilityReady ? baseUrl.startsWith('https:') ? 500000 : 720000 : 990000,
        },
      })),
      http.get('/api/users/kesepain/provider/model-capabilities', () => {
        capabilityRequests.push(baseUrl)
        capabilityReady = true
        return HttpResponse.json({
          ...declared,
          capabilities: {
            ...declared.capabilities,
            limits: { max_input_tokens: baseUrl.startsWith('https:') ? 500000 : 720000 },
          },
        })
      }),
    )
    const app = renderApp('/chat?user=kesepain&session=s1')
    const key = ['overview', 'kesepain', 's1']
    const snapshot = () => app.client.getQueryData<OverviewResponse>(key)?.context_snapshot
    await waitFor(() => expect(snapshot()?.input_limit_tokens).toBe(720000))
    baseUrl = 'https://gateway.example.test'
    capabilityReady = false
    await act(async () => { await app.client.refetchQueries({ queryKey: key }) })
    await waitFor(() => expect(snapshot()?.input_limit_tokens).toBe(500000))
    expect(capabilityRequests).toEqual([original.provider.base_url, baseUrl])
    fireEvent.click(screen.getByTitle('模型与思考档位'))
    const dialog = screen.getByRole('dialog', { name: '模型与上下文' })
    expect(dialog).toHaveTextContent(baseUrl)
    expect(within(dialog).getByText('有效输入上限', { selector: 'dt' }).parentElement).toHaveTextContent('500,000')
  })

  it.each([
    { max_output_tokens: 384000 },
    {},
  ])('能力只声明输出上限或移除容量声明时也刷新模型面板：%j', async (limits) => {
    const original = await fetch('/api/users/kesepain/overview?session_id=s1').then(response => response.json()) as OverviewResponse
    const declared = await fetch('/api/users/kesepain/provider/model-capabilities?model=test-model').then(response => response.json())
    let capabilityReady = false
    let overviewRequests = 0
    server.use(
      http.get('/api/users/kesepain/overview', () => {
        overviewRequests += 1
        return HttpResponse.json({
          ...original,
          context_snapshot: {
            ...original.context_snapshot, available: true,
            input_limit_source: capabilityReady ? 'configuration' : 'max_input_tokens',
            input_limit_tokens: capabilityReady ? 990000 : 500000,
            request_output_limit_tokens: capabilityReady ? limits.max_output_tokens ?? null : 10000,
          },
        })
      }),
      http.get('/api/users/kesepain/provider/model-capabilities', async () => {
        await delay(30)
        capabilityReady = true
        return HttpResponse.json({ ...declared, capabilities: { ...declared.capabilities, limits } })
      }),
    )
    const app = renderApp('/chat?user=kesepain&session=s1')
    const snapshot = () => app.client.getQueryData<OverviewResponse>(['overview', 'kesepain', 's1'])?.context_snapshot
    await waitFor(() => expect(snapshot()?.input_limit_tokens).toBe(990000))
    expect(snapshot()?.request_output_limit_tokens).toBe(limits.max_output_tokens ?? null)
    await waitFor(() => expect(screen.getByTitle('查看上下文与运行状态')).toHaveTextContent('22.4K / 120K'))
    await act(async () => { await delay(50) })
    expect(overviewRequests).toBe(2)
  })

  it('Kemo 顶部模型气泡完全按能力声明展示新档位、排除 none 并原样保存', async () => {
    let savedChanges: Record<string, unknown> | undefined
    server.use(
      http.get('/api/users/kesepain/provider/model-capabilities', ({ request }) => {
        const model = new URL(request.url).searchParams.get('model') || 'test-model'
        return HttpResponse.json({
          user: 'kesepain', protocol: 'kemo', api_valid: true, model, stale: false, warning: '',
          capabilities: {
            model, task: 'llm', input_modalities: ['text'], output_modalities: ['text'], streaming: true,
            reasoning: { supported: true, efforts: ['none', 'low', 'ultra'], summary: true, persisted_state: false },
            tools: { function_calling: true, parallel_calls: false, multimodal_results: false },
            structured_output: true, metadata: {},
            extensions: {
              reasoning_effort_map: { low: 'low', ultra: 'high' },
              reasoning_policy: { mode: 'mapped', logical_efforts: ['low', 'ultra'], collapsed: true },
            },
          },
        })
      }),
      http.patch('/api/users/kesepain/config', async ({ request }) => {
        const body = await request.json() as { changes: Record<string, unknown> }
        savedChanges = body.changes
        return HttpResponse.json({ user: 'kesepain', config: body.changes, redacted_paths: [], updated: true })
      }),
    )

    renderApp('/chat?user=kesepain&session=s1')
    const providerButton = await screen.findByTitle('模型与思考档位')
    await waitFor(() => expect(providerButton).toHaveTextContent('test-model'))
    fireEvent.click(providerButton)
    expect(screen.getByText('此模型的部分思考档位会映射到相同的上游强度。')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('combobox', { name: '顶部模型思考强度' }))
    expect(screen.getByRole('option', { name: /低.*轻度推理/ })).toBeInTheDocument()
    expect(screen.getByRole('option', { name: /ultra.*Kemo 网关声明档位/ })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: /none/i })).not.toBeInTheDocument()
    expect(screen.queryByRole('option', { name: /中.*均衡/ })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('option', { name: /ultra.*Kemo 网关声明档位/ }))
    await waitFor(() => expect(savedChanges).toEqual({ provider: { reasoning_effort: 'ultra' } }))
  })

  it('Kemo 模型声明不支持推理时不展示固定五档', async () => {
    server.use(http.get('/api/users/kesepain/provider/model-capabilities', ({ request }) => {
      const model = new URL(request.url).searchParams.get('model') || 'test-model'
      return HttpResponse.json({
        user: 'kesepain', protocol: 'kemo', api_valid: true, model, stale: false, warning: '',
        capabilities: {
          model, task: 'llm', input_modalities: ['text'], output_modalities: ['text'], streaming: true,
          reasoning: { supported: false, efforts: [], summary: false, persisted_state: false },
          tools: { function_calling: true, parallel_calls: false, multimodal_results: false },
          structured_output: false, metadata: {}, extensions: {},
        },
      })
    }))

    renderApp('/chat?user=kesepain&session=s1')
    const providerButton = await screen.findByTitle('模型与思考档位')
    await waitFor(() => expect(providerButton).toHaveTextContent('test-model'))
    fireEvent.click(providerButton)
    expect(screen.queryByRole('combobox', { name: '顶部模型思考强度' })).not.toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: '输入框思考档位' })).toBeDisabled()
    expect(await within(screen.getByRole('dialog', { name: '模型与上下文' })).findByText('模型未声明推理档位')).toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: '输入框思考档位' })).toHaveTextContent('模型未声明推理档位')
  })

  it('Chat 协议保持固定五档且不请求 Kemo 能力接口', async () => {
    let capabilityRequests = 0
    server.use(
      http.get('/api/users/kesepain/overview', () => HttpResponse.json({
        user: 'kesepain', session_id: '',
        context: { usage: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, estimated: false }, limit: 120000, percent: 0, integration_count: 0, round_limit: 30 },
        provider: { type: 'chat', base_url: 'https://chat.test/v1', model: 'chat-model', reasoning_effort: 'medium', timeout: 120, stream: true, credential_source: 'inline', configured: true },
        counts: { sessions: 0, knowledge_documents: 0, enabled_tools: 0, enabled_agents: 0, active_tasks: 0 },
        context_window: {
          tokens: { total_tokens: 0, capacity_tokens: 120000, percent: 0, source: 'unavailable' },
          conversation: { foreground_rounds: 0, archived_rounds: 0, integration_count: 0, session_tool_calls: 0, total_tool_calls: 0 },
          tasks: { active_plans: 0, waiting_crons: 0 },
          capabilities: { tools_enabled: 0, tools_disabled: 0, agents_enabled: 0 },
          knowledge: { enabled: 0, disabled: 0 },
          messages: { connected: 0 },
          integrations: { expands: 0, senses: 0 },
        },
        runtime_host: { state: 'unmanaged', components: {} }, activities: [], active_plan: null,
      })),
      http.get('/api/users/kesepain/provider/model-capabilities', () => {
        capabilityRequests += 1
        return HttpResponse.json({})
      }),
    )

    renderApp('/chat?user=kesepain&session=s1')
    const providerButton = await screen.findByTitle('模型与思考档位')
    await waitFor(() => expect(providerButton).toHaveTextContent('chat-model'))
    expect(capabilityRequests).toBe(0)
    fireEvent.click(providerButton)
    fireEvent.click(screen.getByRole('combobox', { name: '顶部模型思考强度' }))
    expect(screen.getAllByRole('option')).toHaveLength(5)
    expect(screen.getByRole('option', { name: /最大.*最强推理/ })).toBeInTheDocument()
    expect(capabilityRequests).toBe(0)
  })

  it('上传文件随下一条消息发送并在本轮完成后清除提示', async () => {
    let chatBody: { uploaded_files?: string[] } | undefined
    let streamController!: ReadableStreamDefaultController<Uint8Array>
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      chatBody = JSON.parse(String(init?.body)) as { uploaded_files?: string[] }
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) { streamController = controller },
      }), { headers: { 'Content-Type': 'text/event-stream' } })
    }))
    renderApp('/chat?user=kesepain&session=s1')
    const uploadButton = await screen.findByRole('button', { name: '上传文件' })
    fireEvent.click(uploadButton)
    const fileInput = document.querySelector<HTMLInputElement>('input[type="file"]')
    expect(fileInput).not.toBeNull()
    fireEvent.change(fileInput!, { target: { files: [new File(['attachment'], 'note.md', { type: 'text/markdown' })] } })
    expect(await screen.findByLabelText('待发送附件：note.md')).toBeInTheDocument()

    fireEvent.change(screen.getByRole('textbox', { name: '消息内容' }), { target: { value: '请读取这个文件' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(chatBody?.uploaded_files).toEqual(['note.md']))
    await waitFor(() => expect(screen.queryByLabelText('待发送附件：note.md')).not.toBeInTheDocument())
    expect(screen.getByLabelText('附件：note.md')).toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: '消息内容' })).toHaveValue('')
    expect(screen.getByRole('button', { name: '停止生成' })).toBeInTheDocument()

    streamController.enqueue(new TextEncoder().encode('event: done\ndata: {"type":"done"}\n\n'))
    streamController.close()
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument())
  })

  it('非成功 done 仍立即清除本次提交的图片附件引用', async () => {
    let chatBody: { uploaded_files?: string[] } | undefined
    let streamController!: ReadableStreamDefaultController<Uint8Array>
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      chatBody = JSON.parse(String(init?.body)) as { uploaded_files?: string[] }
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) { streamController = controller },
      }), { headers: { 'Content-Type': 'text/event-stream' } })
    }))

    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByRole('textbox', { name: '消息内容' })
    const fileInput = document.querySelector<HTMLInputElement>('input[type="file"]')
    fireEvent.change(fileInput!, { target: { files: [new File(['image'], 'limited.png', { type: 'image/png' })] } })
    expect(await screen.findByLabelText('待发送附件：limited.png')).toBeInTheDocument()
    fireEvent.change(screen.getByRole('textbox', { name: '消息内容' }), { target: { value: '处理这张图片' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    await waitFor(() => expect(chatBody?.uploaded_files).toEqual(['limited.png']))
    await waitFor(() => expect(screen.queryByLabelText('待发送附件：limited.png')).not.toBeInTheDocument())
    expect(screen.getByLabelText('附件：limited.png')).toBeInTheDocument()

    streamController.enqueue(new TextEncoder().encode('event: done\ndata: {"type":"done","metadata":{"committed":true,"status":"limited"}}\n\n'))
    streamController.close()
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument())
    expect(screen.queryByLabelText('待发送附件：limited.png')).not.toBeInTheDocument()
  })

  function mediaTurn(prompt = '原问题', available = true, answer = '原回答') {
    const requests: Array<{ url: string; body: Record<string, unknown> }> = []
    const attachments = (['image', 'audio', 'video', 'file'] as const).map((media_kind, i) => ({
      asset_id: 'asset_' + i, name: ['image (96).png', 'a.mp3', 'v.mp4', 'f.pdf'][i],
      media_kind, mime_type: ['image/png', 'audio/mpeg', 'video/mp4', 'application/pdf'][i],
      size: 1024, checksum_sha256: String(i).repeat(64), scope: 'file_upload' as const,
      relative_path: ['sub/image (96).png', 'a.mp3', 'v.mp4', 'f.pdf'][i], available: i !== 0 || available,
    }))
    const history = cardHistory({ session_id: 's1', messages: [
      { role: 'user', content: prompt, attachments, integration_id: 'media_turn' },
      { role: 'assistant', content: answer, integration_id: 'media_turn' },
    ] })
    server.use(
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(history)),
      http.post('/api/users/kesepain/sessions/s1/withdraw-integration', async ({ request }) => {
        requests.push({ url: 'withdraw', body: await request.json() as Record<string, unknown> })
        return HttpResponse.json({ integration_id: 'media_turn', integration_count: 1, withdrawn: true, raw_preserved: true,
          content: [{ type: 'text', text: prompt }, { type: 'text', text: '[本轮输入资产] 旧说明' }] })
      }),
      http.post('/api/chat', async ({ request }) => {
        requests.push({ url: 'chat', body: await request.json() as Record<string, unknown> })
        return new HttpResponse('event: done\ndata: {"type":"done","metadata":{"status":"completed","committed":true}}\n\n',
          { headers: { 'Content-Type': 'text/event-stream' } })
      }),
    )
    renderApp('/chat?user=kesepain&session=s1')
    return { requests, attachments }
  }

  it('媒体重发：取消恢复独立草稿，编辑时可增删，发送只带选择的文件及校验值', async () => {
    const { requests, attachments } = mediaTurn()
    const edit = await screen.findByRole('button', { name: '编辑后重发' })
    const composer = screen.getByRole('textbox', { name: '消息内容' })
    const upload = (name: string) => fireEvent.change(document.querySelector<HTMLInputElement>('input[type="file"]')!,
      { target: { files: [new File(['file'], name, { type: 'text/plain' })] } })
    fireEvent.change(composer, { target: { value: '未发送的草稿' } })
    upload('draft.txt')
    await screen.findByLabelText('待发送附件：draft.txt')
    fireEvent.click(edit)
    expect(composer).toHaveValue('原问题')
    expect(screen.queryByLabelText('待发送附件：draft.txt')).not.toBeInTheDocument()
    for (const attachment of attachments) expect(screen.getByLabelText('待发送附件：' + attachment.name)).toBeInTheDocument()
    expect(screen.getByLabelText('预览图片 image (96).png')).toHaveAttribute('href', expect.stringContaining('image'))
    fireEvent.click(screen.getByRole('button', { name: '取消引用 a.mp3' }))
    fireEvent.click(screen.getByRole('button', { name: '取消编辑' }))
    expect(composer).toHaveValue('未发送的草稿')
    expect(screen.getByLabelText('待发送附件：draft.txt')).toBeInTheDocument()
    expect(requests).toEqual([])
    fireEvent.click(edit)
    fireEvent.change(composer, { target: { value: '新问题' } })
    fireEvent.click(screen.getByRole('button', { name: '取消引用 a.mp3' }))
    upload('new.txt')
    await screen.findByLabelText('待发送附件：new.txt')
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(requests.map(item => item.url)).toEqual(['withdraw', 'chat']))
    const selection = {
      uploaded_files: ['sub/image (96).png', 'v.mp4', 'f.pdf', 'new.txt'],
      upload_checksums: { 'sub/image (96).png': '0'.repeat(64), 'v.mp4': '2'.repeat(64), 'f.pdf': '3'.repeat(64) },
    }
    expect(requests[0].body).toMatchObject({ expected_integration_id: 'media_turn', prompt: '原问题', ...selection })
    expect(requests[1].body).toMatchObject({ prompt: '新问题', content: [], ...selection })
    expect(composer).toHaveValue('未发送的草稿')
    expect(screen.getByLabelText('待发送附件：draft.txt')).toBeInTheDocument()
  })

  it('媒体重发：编辑期间组件只能复制，只有输入框确认提交才能携带附件替换', async () => {
    const copy = vi.spyOn(clipboard, 'copyText').mockResolvedValue(undefined)
    const widget = '```kemo-widget\n' + JSON.stringify({
      schema_version: 1, id: 'edit-actions', component: 'button-group', fallback_text: '请选择',
      props: { buttons: [
        { label: '组件发送', action: { type: 'send-message', text: '另一问题' } },
        { label: '组件填入', action: { type: 'fill-input', text: '替换文字' } },
        { label: '组件复制', action: { type: 'copy', text: '复制内容' } },
      ] },
    }) + '\n```'
    const { requests, attachments } = mediaTurn('', true, widget)
    fireEvent.click(await screen.findByRole('button', { name: '编辑后重发' }))
    const input = screen.getByRole('textbox', { name: '消息内容' })
    fireEvent.change(input, { target: { value: '修改中的正文' } })
    fireEvent.click(await screen.findByRole('button', { name: '组件发送' }))
    expect(await screen.findByText('请先发送或取消当前编辑，再使用此操作。')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '组件填入' }))
    fireEvent.click(screen.getByRole('button', { name: '组件复制' }))
    await waitFor(() => expect(copy).toHaveBeenCalledWith('复制内容'))
    expect(input).toHaveValue('修改中的正文')
    for (const file of attachments) expect(screen.getByLabelText('待发送附件：' + file.name)).toBeInTheDocument()
    expect(requests).toEqual([])
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(requests.map(value => value.url)).toEqual(['withdraw', 'chat']))
    expect(requests[0].body).toMatchObject({ expected_integration_id: 'media_turn', prompt: '' })
    expect(requests[1].body).toMatchObject({ prompt: '修改中的正文', uploaded_files: attachments.map(file => file.relative_path) })
  })

  it('媒体重发：重新生成使用原附件而非旧资产说明，不改待发送草稿', async () => {
    const { requests, attachments } = mediaTurn()
    const retry = await screen.findByRole('button', { name: '重试智能体回复' })
    const composer = screen.getByRole('textbox', { name: '消息内容' })
    fireEvent.change(composer, { target: { value: '下一条草稿' } })
    fireEvent.click(retry)
    await waitFor(() => expect(requests).toHaveLength(2))
    expect(requests[0].body).toMatchObject({ expected_integration_id: 'media_turn', expected_integration_count: 1 })
    expect(requests[1].body).toMatchObject({
      prompt: '原问题', content: [], uploaded_files: attachments.map(value => value.relative_path),
    })
    expect(composer).toHaveValue('下一条草稿')
  })

  it('媒体重发：撤回预检发现文件改变时，原消息和编辑中的附件都保留', async () => {
    const { requests } = mediaTurn()
    server.use(http.post('/api/users/kesepain/sessions/s1/withdraw-integration', () =>
      HttpResponse.json({ error: { code: 'conflict', message: '附件内容已改变，请移除或重新上传' } }, { status: 409 })))
    fireEvent.click(await screen.findByRole('button', { name: '编辑后重发' }))
    const composer = screen.getByRole('textbox', { name: '消息内容' })
    fireEvent.change(composer, { target: { value: '修改中' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await screen.findByText('附件内容已改变，请移除或重新上传')
    expect(composer).toHaveValue('修改中')
    expect(screen.getByText('原回答')).toBeInTheDocument()
    expect(screen.getByLabelText('待发送附件：image (96).png')).toBeInTheDocument()
    expect(requests).toHaveLength(0)
  })

  it('媒体重发：发送时文件消失，显示真实错误并恢复输入，不当作断流', async () => {
    const { requests } = mediaTurn()
    server.use(http.post('/api/chat', () =>
      HttpResponse.json({ error: { code: 'not_found', message: '上传文件不存在，请移除或重新上传' } }, { status: 404 })))
    fireEvent.click(await screen.findByRole('button', { name: '编辑后重发' }))
    const composer = screen.getByRole('textbox', { name: '消息内容' })
    fireEvent.change(composer, { target: { value: '校验之后文件丢失' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await screen.findByText('上传文件不存在，请移除或重新上传')
    expect(requests.map(item => item.url)).toEqual(['withdraw'])
    expect(composer).toHaveValue('校验之后文件丢失')
    expect(screen.getByLabelText('待发送附件：image (96).png')).toBeInTheDocument()
    expect(screen.queryByText('校验之后文件丢失', { selector: 'p' })).not.toBeInTheDocument()
  })

  it('媒体重发：纯附件轮次也可编辑，失效时阻止撤回，显式移除后可发', async () => {
    const { requests } = mediaTurn('', false)
    fireEvent.click(await screen.findByRole('button', { name: '编辑后重发' }))
    expect(screen.getByText('附件不可用，请移除或重新上传。')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await screen.findByText('image (96).png：附件不可用，请移除或重新上传。')
    expect(requests).toHaveLength(0)
    fireEvent.click(screen.getByRole('button', { name: '取消引用 image (96).png' }))
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(requests).toHaveLength(2))
    expect(requests[0].body.prompt).toBe('')
    expect(requests[1].body).toMatchObject({ prompt: '', uploaded_files: ['a.mp3', 'v.mp4', 'f.pdf'] })
  })

  it('历史图片附件显示缩略图和下载入口', async () => {
    server.use(http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
      user: 'kesepain', source: 'web', session_id: 's1',
      messages: [
        {
          role: 'user', content: '请识别这张图', attachments: [{
            asset_id: 'asset_photo', name: 'photo.png', media_kind: 'image',
            mime_type: 'image/png', size: 1024, checksum_sha256: 'a'.repeat(64),
            scope: 'file_upload', relative_path: 'photo.png', available: true,
          }],
        },
        { role: 'assistant', content: '图片识别完成' },
      ],
      integrations: [], integration_traces: [],
    }))))

    renderApp('/chat?user=kesepain&session=s1')

    const card = await screen.findByLabelText('附件：photo.png')
    expect(within(card).getByRole('img', { name: 'photo.png' })).toHaveAttribute('src', expect.stringContaining('/attachment-thumbnails/'))
    expect(within(card).getByRole('button', { name: '下载附件 photo.png' })).toBeInTheDocument()
  })

  it('源文件已清理时仍保留轻量图片缩略图', async () => {
    server.use(http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
      user: 'kesepain', source: 'web', session_id: 's1',
      messages: [
        {
          role: 'user', content: '', attachments: [{
            asset_id: 'asset_removed', name: 'removed.png', media_kind: 'image',
            mime_type: 'image/png', size: 2048, checksum_sha256: 'd'.repeat(64),
            scope: 'file_upload', relative_path: 'removed.png', available: false,
          }],
        },
        { role: 'assistant', content: '此前已处理该图片' },
      ],
      integrations: [], integration_traces: [],
    }))))

    renderApp('/chat?user=kesepain&session=s1')

    const card = await screen.findByLabelText('已清理附件：removed.png')
    expect(within(card).getByText(/源文件已清理/)).toBeInTheDocument()
    expect(within(card).getByRole('img', { name: 'removed.png' })).toHaveAttribute('src', expect.stringContaining('/attachment-thumbnails/'))
    expect(within(card).queryByRole('button', { name: /下载附件/ })).not.toBeInTheDocument()
    expect(screen.queryByText('[附件] removed.png')).not.toBeInTheDocument()
  })

  it('切换到其他页面后保留当前会话的未发送文本和附件', async () => {
    renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(composer, { target: { value: '这段内容还没有发送' } })
    const fileInput = document.querySelector<HTMLInputElement>('input[type="file"]')
    expect(fileInput).not.toBeNull()
    fireEvent.change(fileInput!, { target: { files: [new File(['draft'], 'draft-note.md', { type: 'text/markdown' })] } })
    expect(await screen.findByLabelText('待发送附件：draft-note.md')).toBeInTheDocument()
    expect(screen.getByLabelText('待发送附件：draft-note.md')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('link', { name: /^配置$/ }))
    expect(await screen.findByRole('heading', { name: '配置' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('link', { name: /^对话$/ }))

    expect(await screen.findByRole('textbox', { name: '消息内容' })).toHaveValue('这段内容还没有发送')
    expect(screen.getByLabelText('待发送附件：draft-note.md')).toBeInTheDocument()
  })

  it('上传过程中切换页面时仍把完成结果写回原会话草稿', async () => {
    let releaseUpload!: () => void
    const uploadGate = new Promise<void>((resolve) => { releaseUpload = resolve })
    server.use(http.post('/api/users/kesepain/files/file_upload/upload', async ({ request }) => {
      await uploadGate
      return HttpResponse.json({
        user: 'kesepain',
        scope: 'file_upload',
        path: new URL(request.url).searchParams.get('path'),
        size: 4,
        updated: true,
      })
    }))
    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByRole('textbox', { name: '消息内容' })
    const fileInput = document.querySelector<HTMLInputElement>('input[type="file"]')
    fireEvent.change(fileInput!, { target: { files: [new File(['late'], 'late.png', { type: 'image/png' })] } })
    expect(await screen.findByText('正在上传 1 个文件…')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('link', { name: /^配置$/ }))
    await screen.findByRole('heading', { name: '配置' })
    releaseUpload()
    fireEvent.click(screen.getByRole('link', { name: /^对话$/ }))

    expect(await screen.findByLabelText('待发送附件：late.png')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '上传文件' })).toBeEnabled()
  })

  it('聊天请求失败时在空草稿内同时恢复本次文本和附件', async () => {
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      return HttpResponse.json({ error: { message: 'Provider 暂时不可用' } }, { status: 502 })
    }))
    renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' })
    const fileInput = document.querySelector<HTMLInputElement>('input[type="file"]')
    fireEvent.change(fileInput!, { target: { files: [new File(['retry'], 'retry.txt', { type: 'text/plain' })] } })
    expect(await screen.findByLabelText('待发送附件：retry.txt')).toBeInTheDocument()
    fireEvent.change(composer, { target: { value: '失败后需要恢复' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    await waitFor(() => expect(screen.getByRole('textbox', { name: '消息内容' })).toHaveValue('失败后需要恢复'))
    expect(screen.getAllByLabelText('待发送附件：retry.txt')).toHaveLength(1)
    expect(screen.getByLabelText('附件：retry.txt')).toBeInTheDocument()
  })

  it('响应流缺少终态后重发不会把新正文和思考累加到旧尝试', async () => {
    let attempt = 0
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      attempt += 1
      if (attempt === 1) {
        return new Response(
          'event: reasoning_delta\ndata: {"type":"reasoning_delta","content":"旧思考"}\n\n'
          + 'event: tool_call_start\ndata: {"type":"tool_call_start","tool_call_id":"shared-call","tool_name":"file","arguments":{}}\n\n'
          + 'event: text_delta\ndata: {"type":"text_delta","content":"旧正文"}\n\n',
          { headers: { 'Content-Type': 'text/event-stream' } },
        )
      }
      return new Response(
        'event: reasoning_delta\ndata: {"type":"reasoning_delta","content":"新思考"}\n\n'
        + 'event: tool_call_start\ndata: {"type":"tool_call_start","tool_call_id":"shared-call","tool_name":"shell","arguments":{}}\n\n'
        + 'event: tool_call_result\ndata: {"type":"tool_call_result","tool_call_id":"shared-call","tool_name":"shell","result":{"ok":true}}\n\n'
        + 'event: text_delta\ndata: {"type":"text_delta","content":"新正文"}\n\n'
        + 'event: done\ndata: {"type":"done","metadata":{"committed":true}}\n\n',
        { headers: { 'Content-Type': 'text/event-stream' } },
      )
    }))

    renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(composer, { target: { value: '请重试这项任务' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    expect((await screen.findAllByText('响应流在终态事件到达前结束，未收到最终状态')).length).toBeGreaterThan(0)
    await waitFor(() => expect(composer).toHaveValue('请重试这项任务'))
    expect(screen.getByText('旧正文')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    expect(await screen.findByText('新正文')).toBeInTheDocument()
    expect(screen.getByText('旧正文')).toBeInTheDocument()
    expect(screen.queryByText('旧正文新正文')).not.toBeInTheDocument()
    expect(screen.queryByText('旧思考新思考')).not.toBeInTheDocument()
    expect(attempt).toBe(2)
  })

  it('自动重试事件会保留失败尝试快照并隔离新尝试，不产生累加', async () => {
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      return new Response(
        'event: reasoning_delta\ndata: {"type":"reasoning_delta","content":"旧思考"}\n\n'
        + 'event: tool_call_start\ndata: {"type":"tool_call_start","tool_call_id":"old-call","tool_name":"old-tool","arguments":{"value":"before-retry"}}\n\n'
        + 'event: tool_call_result\ndata: {"type":"tool_call_result","tool_call_id":"old-call","tool_name":"old-tool","result":{"ok":true},"metadata":{"status":"completed"}}\n\n'
        + 'event: text_delta\ndata: {"type":"text_delta","content":"旧正文"}\n\n'
        + 'event: retrying\ndata: {"type":"retrying","content":"正在自动重试","metadata":{"failed_attempt":1,"next_attempt":2,"max_attempts":6}}\n\n'
        + 'event: reasoning_delta\ndata: {"type":"reasoning_delta","content":"新思考"}\n\n'
        + 'event: tool_call_start\ndata: {"type":"tool_call_start","tool_call_id":"new-call","tool_name":"new-tool","arguments":{"value":"after-retry"}}\n\n'
        + 'event: tool_call_result\ndata: {"type":"tool_call_result","tool_call_id":"new-call","tool_name":"new-tool","result":{"ok":true},"metadata":{"status":"completed"}}\n\n'
        + 'event: text_delta\ndata: {"type":"text_delta","content":"新正文"}\n\n'
        + 'event: done\ndata: {"type":"done","metadata":{"status":"completed","committed":true}}\n\n',
        { headers: { 'Content-Type': 'text/event-stream' } },
      )
    }))

    renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(composer, { target: { value: '自动重试' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))

    expect(await screen.findByText('新正文')).toBeInTheDocument()
    expect(screen.getByText('旧正文')).toBeInTheDocument()
    expect(screen.getByText('旧思考')).toBeInTheDocument()
    expect(screen.getByText('old-tool')).toBeInTheDocument()
    expect(screen.getByText('new-tool')).toBeInTheDocument()
    expect(screen.queryByText('旧正文新正文')).not.toBeInTheDocument()
    expect(screen.queryByText(/运行出现问题，正在自动重试/)).not.toBeInTheDocument()
  })

  it('自动重试期间刷新历史只显示一次本轮输入，保留同文的上一轮和实时回复', async () => {
    const prompt = '再次检查这个任务'
    let currentStored = false
    let closed = false
    let chatRequests = 0
    let streamController!: ReadableStreamDefaultController<Uint8Array>
    const encoder = new TextEncoder()
    server.use(http.get('/api/users/kesepain/sessions/s1/history', () => {
      const history = cardHistory({
        user: 'kesepain', session_id: 's1',
        messages: [
          { role: 'user', content: prompt },
          { role: 'assistant', content: '上一轮结果' },
          ...(currentStored ? [
            { role: 'user', content: prompt },
            { role: 'assistant', content: '失败尝试正文', level: 'interim' as const },
            ...(closed ? [{ role: 'assistant', content: '重试后的实时正文' }] : []),
          ] : []),
        ],
        integrations: [
          { integration_number: 1 },
          ...(currentStored ? [{ integration_number: 2, response_closed: closed }] : []),
        ],
      })
      return HttpResponse.json({
        ...history,
        user_messages: history.cards.filter((card) => card.raw_level === 'initial').map((card, index) => ({
          ...card.message, card_id: card.card_id, seq: card.seq, integration_number: index + 1,
        })),
      })
    }))
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      chatRequests += 1
      currentStored = true
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) { streamController = controller },
      }), { headers: { 'Content-Type': 'text/event-stream' } })
    }))
    const app = renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('上一轮结果')
    const composer = screen.getByRole('textbox', { name: '消息内容' })
    fireEvent.change(composer, { target: { value: prompt } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(chatRequests).toBe(1))
    streamController.enqueue(encoder.encode(
      'event: text_delta\ndata: {"type":"text_delta","content":"失败尝试正文"}\n\n'
      + 'event: retrying\ndata: {"type":"retrying","metadata":{"phase":"provider","partial_response":true,"failed_attempt":1,"next_attempt":2,"failed_request_id":"failed-request"}}\n\n'
      + 'event: text_delta\ndata: {"type":"text_delta","content":"重试后的实时正文"}\n\n',
    ))
    await screen.findByText(assistantText('重试后的实时正文'))
    await act(async () => {
      await app.client.invalidateQueries({ queryKey: ['history', 'kesepain', 's1'] })
      await delay(0)
    })
    expect(screen.getAllByText(prompt)).toHaveLength(2)
    expect(screen.getAllByText('失败尝试正文')).toHaveLength(1)
    // 轮次计数改成面板里的文字，原来的 progressbar 已随进度条移除
    fireEvent.pointerEnter(screen.getByRole('button', { name: '用户消息历史' }))
    expect(screen.getByText('2 轮对话')).toBeInTheDocument()
    fireEvent.pointerLeave(screen.getByRole('button', { name: '用户消息历史' }))
    expect(screen.getByRole('button', { name: '停止生成' })).toBeInTheDocument()

    closed = true
    streamController.enqueue(encoder.encode('event: done\ndata: {"type":"done","metadata":{"committed":true,"status":"completed"}}\n\n'))
    streamController.close()
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument())
    expect(screen.getByText(assistantText('重试后的实时正文'))).toBeInTheDocument()
    await waitFor(() => expect(document.querySelector('[data-user-message-id="history_card_s1_3_user"]')).not.toBeNull())
    expect(screen.getAllByText(prompt)).toHaveLength(2)
    expect(screen.getAllByText(assistantText('重试后的实时正文'))).toHaveLength(1)
    expect(chatRequests).toBe(1)
  })

  it('从剪贴板粘贴多个文件后允许不输入文字直接发送附件', async () => {
    let chatBody: { prompt?: string; uploaded_files?: string[] } | undefined
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      chatBody = JSON.parse(String(init?.body)) as { prompt?: string; uploaded_files?: string[] }
      return new Response('event: done\ndata: {"type":"done"}\n\n', { headers: { 'Content-Type': 'text/event-stream' } })
    }))
    renderApp('/chat?user=kesepain&session=s1')
    const input = await screen.findByRole('textbox', { name: '消息内容' })
    const screenshot = new File(['png'], 'screenshot.png', { type: 'image/png' })
    const archive = new File(['zip'], 'bundle.zip', { type: 'application/zip' })
    fireEvent.paste(input, {
      clipboardData: { items: [], files: [screenshot, archive] },
    })

    expect(await screen.findByLabelText('待发送附件：screenshot.png')).toBeInTheDocument()
    expect(screen.getByLabelText('待发送附件：bundle.zip')).toBeInTheDocument()
    const imageCard = screen.getByLabelText('待发送附件：screenshot.png')
    expect(within(imageCard).getByRole('img', { name: 'screenshot.png' })).toBeInTheDocument()
    expect(within(imageCard).getByRole('link', { name: '预览图片 screenshot.png' })).toHaveAttribute('href', expect.stringContaining('/preview?path=screenshot.png'))
    const fileCard = screen.getByLabelText('待发送附件：bundle.zip')
    expect(within(fileCard).getByRole('img', { name: '文件缩略图' })).toBeInTheDocument()
    fireEvent.click(within(fileCard).getByRole('button', { name: '取消引用 bundle.zip' }))
    expect(screen.queryByLabelText('待发送附件：bundle.zip')).not.toBeInTheDocument()
    expect(screen.getByLabelText('待发送附件：screenshot.png')).toBeInTheDocument()
    const sendButton = screen.getByRole('button', { name: '发送' })
    expect(sendButton).toBeEnabled()
    fireEvent.click(sendButton)

    await waitFor(() => expect(chatBody).toEqual(expect.objectContaining({
      prompt: '',
      uploaded_files: ['screenshot.png'],
    })))
  })

  it('在输入框输入斜杠显示操作列表并能直接执行压缩', async () => {
    let compressionCalled = false
    const historyMessages = [
      { role: 'user', content: '上一条问题' },
      { role: 'assistant', content: '上一条回答' },
    ]
    server.use(
      http.get('/api/users/kesepain/sessions/s1/summary-card', () => HttpResponse.json({
        session_id: 's1', source: 'web', has_summary: compressionCalled,
        summary: compressionCalled ? {
          card_id: 'summary', seq: 2, view_revision: 2, compression_stage: 1, view_tokens: 40,
          covered_through_seq: 2, absorbed_count: 1, retained_user_seqs: [1], created_at: null,
          format: 'markdown', checkpoint_text: '## 手动压缩后更新',
        } : null,
        context_stats: { active_tokens: 80, active_cards: 2, last_seq: 2, view_epoch: Number(compressionCalled) },
      })),
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: historyMessages, integrations: [], integration_traces: [],
      }))),
      http.post('/api/users/kesepain/sessions/s1/compress', () => {
        compressionCalled = true
        return HttpResponse.json({
          user: 'kesepain', source: 'web', session_id: 's1', requested: true,
          compressed: true, absorbed_cards: 2, summary_exists: true,
          context: { absorbed_cards: 2 },
          memory: {
            status: 'queued', user: 'kesepain', source: 'web', session_id: 's1',
            integration_number: 2, candidates: 0, processed_seq: 0, target_seq: 2,
            pending_cards: 2, extraction: null,
            retry_pending: false,
          },
        })
      }),
    )
    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('上一条回答')
    act(() => openWorkspaceSummary('kesepain'))
    expect(await screen.findByText('当前对话还没有压缩摘要。')).toBeVisible()

    expect(screen.queryByRole('button', { name: '展开对话操作' })).not.toBeInTheDocument()
    const input = screen.getByRole('textbox', { name: '消息内容' })
    fireEvent.change(input, { target: { value: '/' } })
    const slashMenu = await screen.findByRole('listbox', { name: '对话操作' })
    expect(within(slashMenu).getAllByRole('option')).toHaveLength(5)
    expect(within(slashMenu).getByRole('option', { name: /直接新建对话/ })).toBeInTheDocument()
    expect(within(slashMenu).getByRole('option', { name: /保存并新建对话/ })).toBeInTheDocument()
    expect(within(slashMenu).getByRole('option', { name: /清空此对话/ })).toBeInTheDocument()
    expect(within(slashMenu).getByRole('option', { name: /压缩当前上下文/ })).toBeInTheDocument()

    fireEvent.change(input, { target: { value: '/compress' } })
    fireEvent.click(await screen.findByRole('option', { name: /压缩当前上下文/ }))
    await waitFor(() => expect(compressionCalled).toBe(true))
    expect(await screen.findByText('压缩完成')).toBeInTheDocument()
    expect(await screen.findByRole('heading', { name: '手动压缩后更新' })).toBeVisible()
  })

  it('自动压缩 ready 及本轮提交后分别刷新当前会话摘要', async () => {
    let seq = 3
    server.use(http.get('/api/users/kesepain/sessions/s1/summary-card', () => HttpResponse.json({
      session_id: 's1', source: 'web', has_summary: seq >= 5, summary: seq >= 5 ? {
        card_id: 'summary', seq: 5, view_revision: 2, compression_stage: 1, view_tokens: 40,
        covered_through_seq: 5, absorbed_count: 2, retained_user_seqs: [1], created_at: null,
        format: 'markdown', checkpoint_text: '## 自动压缩已提交',
      } : null,
      context_stats: { active_tokens: 80, active_cards: 2, last_seq: seq, view_epoch: Number(seq >= 5) },
    })))
    const read = globalThis.fetch.bind(globalThis)
    let stream: ReadableStreamDefaultController<Uint8Array> | undefined
    vi.stubGlobal('fetch', (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return read(input, init)
      return Promise.resolve(new Response(new ReadableStream<Uint8Array>({ start: value => { stream = value } }), {
        headers: { 'Content-Type': 'text/event-stream' },
      }))
    })
    renderApp('/chat?user=kesepain&session=s1')
    const input = await screen.findByRole('textbox', { name: '消息内容' })
    act(() => openWorkspaceSummary('kesepain'))
    expect(await screen.findByText('最新卡片 #3')).toBeVisible()
    fireEvent.change(input, { target: { value: '验证自动压缩' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(stream).toBeDefined())
    const emit = (type: string, metadata: Record<string, unknown>) =>
      stream!.enqueue(new TextEncoder().encode('event: ' + type + '\ndata: ' + JSON.stringify({ type, metadata }) + '\n\n'))
    try {
      seq = 5
      await act(async () => { emit('context_compression', { status: 'ready' }) })
      expect(await screen.findByRole('heading', { name: '自动压缩已提交' })).toBeVisible()
      seq = 6
      await act(async () => { emit('done', { committed: true, status: 'completed' }); stream!.close() })
      expect(await screen.findByText('最新卡片 #6')).toBeVisible()
    } finally {
      if (seq !== 6) stream!.close()
    }
  })

  it('/new 直接新建且不关闭被其他窗口占用的旧对话', async () => {
    let creates = 0
    const closes = vi.fn(() => HttpResponse.json({
      user: 'kesepain', source: 'web', session_id: 's1', closed: false,
      deferred: true, active_clients: 2, retry_after_seconds: 90,
    }))
    const deletes = vi.fn(() => HttpResponse.json({ deleted: true }))
    const extracts = vi.fn(() => HttpResponse.json({ status: 'queued' }))
    const releasedClients: string[] = []
    server.use(
      http.post('/api/users/kesepain/sessions/s1/close', closes),
      http.delete('/api/users/kesepain/sessions/s1', deletes),
      http.post('/api/users/kesepain/sessions/s1/extract-memory', extracts),
      http.post('/api/users/kesepain/sessions/s1/lease/release', async ({ request }) => {
        const body = await request.json() as { client_id: string }
        releasedClients.push(body.client_id)
        return HttpResponse.json({ released: true })
      }),
      http.post('/api/users/kesepain/sessions', async ({ request }) => {
        creates += 1
        const body = await request.json() as { client_id: string }
        return HttpResponse.json(createdResponse('direct_new', body.client_id))
      }),
      http.get('/api/users/kesepain/sessions/direct_new/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 'direct_new',
        messages: [], integrations: [], integration_traces: [],
      }))),
    )
    const app = renderApp('/chat?user=kesepain&session=s1')
    const input = await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(input, { target: { value: '/new' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(app.getSearch()).toContain('session=direct_new'))
    await waitFor(() => expect(releasedClients).toHaveLength(1))
    expect(creates).toBe(1)
    expect(closes).not.toHaveBeenCalled()
    expect(deletes).not.toHaveBeenCalled()
    expect(extracts).not.toHaveBeenCalled()
    expect(screen.queryByText(/尚未关闭，也未启动后台提取/)).not.toBeInTheDocument()
    expect(await screen.findByRole('textbox', { name: '消息内容' })).toHaveValue('')
  })

  it('直接新建失败时保留旧对话和草稿，可重试且不保存旧对话', async () => {
    let shouldFail = true
    const closes = vi.fn(() => HttpResponse.json({ closed: true }))
    server.use(
      http.post('/api/users/kesepain/sessions/s1/close', closes),
      http.post('/api/users/kesepain/sessions', async ({ request }) => {
        if (shouldFail) return HttpResponse.json({ error: { message: 'Fixture direct creation failed' } }, { status: 500 })
        const body = await request.json() as { client_id: string }
        return HttpResponse.json(createdResponse('direct_retry', body.client_id))
      }),
      http.get('/api/users/kesepain/sessions/direct_retry/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 'direct_retry',
        messages: [], integrations: [], integration_traces: [],
      }))),
    )
    const app = renderApp('/chat?user=kesepain&session=s1')
    fireEvent.change(await screen.findByRole('textbox', { name: '消息内容' }), {
      target: { value: '新建失败时保留的草稿' },
    })
    runConversationCommand(/直接新建对话/)
    expect(await screen.findByText('Fixture direct creation failed')).toBeInTheDocument()
    expect(app.getSearch()).toContain('session=s1')
    expect(screen.getByRole('textbox', { name: '消息内容' })).toHaveValue('新建失败时保留的草稿')
    expect(closes).not.toHaveBeenCalled()
    shouldFail = false
    runConversationCommand(/直接新建对话/)
    await waitFor(() => expect(app.getSearch()).toContain('session=direct_retry'))
    expect(screen.queryByText('Fixture direct creation failed')).not.toBeInTheDocument()
    expect(closes).not.toHaveBeenCalled()
  })

  it('没有可压缩历史时显示无操作结果', async () => {
    server.use(
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [{ role: 'user', content: '问题' }, { role: 'assistant', content: '最后一轮正文' }],
        integrations: [], integration_traces: [],
      }))),
      http.post('/api/users/kesepain/sessions/s1/compress', () => HttpResponse.json({
        user: 'kesepain', source: 'web', session_id: 's1', requested: true,
        compressed: false, absorbed_cards: 0,
        context: { compression_needed: false },
        memory: { status: 'skipped', candidates: 0, reason: 'already_processed' },
      })),
    )
    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('最后一轮正文')
    runConversationCommand(/手动进行一次上下文压缩/)
    expect(await screen.findByText('压缩完成')).toBeInTheDocument()
  })

  it('取消编辑保留原对话；确认重发被拒绝时保留修改草稿', async () => {
    const undoBodies: Record<string, unknown>[] = []
    const historyMessages = [
      { role: 'user', content: '第一条问题' },
      { role: 'assistant', content: '第一条回答' },
      { role: 'user', content: '第二条问题' },
      { role: 'assistant', content: '第二条回答' },
    ]
    const historyIntegrations = [
      { integration_id: 'i_1', integration_number: 1 },
      { integration_id: 'i_2', integration_number: 2 },
    ]
    server.use(
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: historyMessages,
        integrations: historyIntegrations,
        integration_traces: [], pagination: { integration_count: historyIntegrations.length },
      }))),
      http.post('/api/users/kesepain/sessions/s1/withdraw-integration', async ({ request }) => {
        const body = await request.json() as Record<string, unknown>
        undoBodies.push(body)
        return HttpResponse.json({ error: { code: 'conflict', status: 409,
          message: '该轮内容已合并进压缩摘要，无法单独撤回' } }, { status: 409 })
      }),
    )

    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('第二条回答')
    const editButtons = screen.getAllByRole('button', { name: '编辑后重发' })
    expect(editButtons).toHaveLength(1)
    const input = screen.getByRole('textbox', { name: '消息内容' })
    fireEvent.change(input, { target: { value: '原有未发送草稿' } })

    fireEvent.click(editButtons[0])
    await waitFor(() => expect(input).toHaveValue('第二条问题'))
    expect(undoBodies).toEqual([])
    expect(screen.getByText('第二条回答')).toBeInTheDocument()
    expect(screen.getByText('第一条回答')).toBeInTheDocument()
    expect(screen.getByText('修改后发送将替换最新一轮；取消编辑保留原对话。')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '取消编辑' }))
    expect(input).toHaveValue('原有未发送草稿')
    expect(screen.getByText('第二条问题')).toBeInTheDocument()
    expect(screen.getByText('第二条回答')).toBeInTheDocument()
    expect(undoBodies).toEqual([])

    fireEvent.click(screen.getByRole('button', { name: '编辑后重发' }))
    expect(input).toHaveValue('第二条问题')
    fireEvent.change(input, { target: { value: '第二条修改后的问题' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await screen.findByText('该轮内容已合并进压缩摘要，无法单独撤回')
    expect(undoBodies).toEqual([{ expected_integration_id: 'i_2', expected_integration_count: 2, prompt: '第二条问题' }])
    expect(input).toHaveValue('第二条修改后的问题')
    expect(screen.getByText('第二条回答')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '取消编辑' }))
    expect(input).toHaveValue('原有未发送草稿')
    expect(screen.getByText('第一条回答')).toBeInTheDocument()
  })

  it('唯一第一轮编辑后保持对话布局并可在原会话重新发送', async () => {
    const welcomeText = /kemo-agent 已就绪/
    let undoBody: Record<string, unknown> | null = null
    let chatBody: Record<string, unknown> | null = null
    const requestOrder: string[] = []
    let withdrawn = false
    const historyMessages = [
      { role: 'user', content: '第一轮原问题' },
      { role: 'assistant', content: '第一轮原回答' },
    ]
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      requestOrder.push('chat')
      chatBody = JSON.parse(String(init?.body || '{}')) as Record<string, unknown>
      historyMessages.push(
        { role: 'user', content: '修改后的第一轮问题' },
        { role: 'assistant', content: '修改后的第一轮回答' },
      )
      return new Response(
        'event: text_delta\ndata: {"type":"text_delta","content":"修改后的第一轮回答"}\n\n'
        + 'event: done\ndata: {"type":"done","metadata":{"committed":true}}\n\n',
        { headers: { 'Content-Type': 'text/event-stream' } },
      )
    }))
    server.use(
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: historyMessages, integrations: [{ integration_number: 1, withdrawn }], pagination: {},
      }))),
      http.post('/api/users/kesepain/sessions/s1/withdraw-integration', async ({ request }) => {
        requestOrder.push('withdraw')
        undoBody = await request.json() as Record<string, unknown>
        withdrawn = true
        return HttpResponse.json({
          user: 'kesepain', source: 'web', session_id: 's1', found: true,
          withdrawn: true, raw_preserved: true, integration_id: 'i_1', integration_count: 1, prompt: '第一轮原问题',
          content: [{ type: 'text', text: '第一轮原问题' }],
        })
      }),
    )

    const { getSearch } = renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('第一轮原回答')
    fireEvent.click(screen.getByRole('button', { name: '编辑后重发' }))

    const input = screen.getByRole('textbox', { name: '消息内容' })
    await waitFor(() => expect(input).toHaveValue('第一轮原问题'))
    expect(undoBody).toBeNull()
    expect(screen.getByText('第一轮原回答')).toBeInTheDocument()
    expect(screen.queryByText(welcomeText)).not.toBeInTheDocument()
    expect(screen.getByText('修改后发送将替换最新一轮；取消编辑保留原对话。')).toBeInTheDocument()

    fireEvent.change(input, { target: { value: '修改后的第一轮问题' } })
    const sendButton = screen.getByRole('button', { name: '发送' })
    expect(sendButton).toBeEnabled()
    fireEvent.click(sendButton)

    await waitFor(() => expect(undoBody).toEqual({ expected_integration_id: 'i_1', expected_integration_count: 1, prompt: '第一轮原问题' }))
    await waitFor(() => expect(chatBody).toMatchObject({
      session_id: 's1',
      prompt: '修改后的第一轮问题',
    }))
    expect(getSearch()).toContain('session=s1')
    expect(await screen.findByText('修改后的第一轮回答')).toBeInTheDocument()
    expect(requestOrder).toEqual(['withdraw', 'chat'])
    expect(screen.queryByText('第一轮原回答')).not.toBeInTheDocument()
    expect(screen.queryByText(welcomeText)).not.toBeInTheDocument()
  })

  it('消息跟进默认不引导，排序后按队列顺序自动发送下一轮', async () => {
    let firstController!: ReadableStreamDefaultController<Uint8Array>
    const prompts: string[] = []
    let guidanceRequests = 0
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    server.use(http.post('/api/runs/:runId/guidance', () => {
      guidanceRequests += 1
      return HttpResponse.json({ status: 'accepted_current_run' })
    }))
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      prompts.push(String(JSON.parse(String(init?.body || '{}')).prompt || ''))
      if (prompts.length === 1) return new Response(new ReadableStream<Uint8Array>({ start(controller) { firstController = controller } }), { headers: { 'Content-Type': 'text/event-stream' } })
      return new Response('event: done\ndata: {"type":"done","metadata":{"committed":true}}\n\n', { headers: { 'Content-Type': 'text/event-stream' } })
    }))
    renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(composer, { target: { value: '当前任务' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(prompts).toEqual(['当前任务']))
    for (const text of ['跟进A', '跟进B']) {
      fireEvent.change(composer, { target: { value: text } })
      fireEvent.keyDown(composer, { key: 'Enter' })
    }
    fireEvent.change(composer, { target: { value: '跟进C' } })
    fireEvent.keyDown(composer, { key: 'Enter' })
    fireEvent.click(screen.getByRole('button', { name: '展开跟进消息' }))
    expect(screen.getAllByRole('article', { name: /^消息跟进 \d+$/ })).toHaveLength(3)
    expect(guidanceRequests).toBe(0)
    expect(prompts).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: '上移消息跟进 3' }))
    fireEvent.click(screen.getByRole('button', { name: '上移消息跟进 2' }))
    expect(screen.getByRole('article', { name: '消息跟进 1' })).toHaveTextContent('跟进C')
    firstController.enqueue(new TextEncoder().encode('event: done\ndata: {"type":"done","metadata":{"committed":true}}\n\n'))
    firstController.close()
    await waitFor(() => expect(prompts).toEqual(['当前任务', '跟进C', '跟进A', '跟进B']))
    await waitFor(() => expect(screen.queryByLabelText('消息跟进队列')).not.toBeInTheDocument())
    expect(guidanceRequests).toBe(0)
  })

  it('运行中只在输入框上方展示最新引导，结束后展开过程才按顺序看到引导', async () => {
    let streamController!: ReadableStreamDefaultController<Uint8Array>
    let markChatStarted!: () => void
    const chatStarted = new Promise<void>((resolve) => { markChatStarted = resolve })
    const encoder = new TextEncoder()
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          streamController = controller
          markChatStarted()
        },
      })
      return new Response(stream, { headers: { 'Content-Type': 'text/event-stream' } })
    }))

    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(screen.getByRole('textbox', { name: '消息内容' }), { target: { value: '开始处理任务' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await chatStarted

    fireEvent.change(screen.getByRole('textbox', { name: '消息内容' }), { target: { value: '先检查目录' } })
    fireEvent.keyDown(screen.getByRole('textbox', { name: '消息内容' }), { key: 'Enter', ctrlKey: true })
    const firstCurrent = await screen.findByText('正在引导')
    const firstCard = firstCurrent.closest('article')!
    const guidancePreview = firstCard.closest('.composer-guidance-preview')!
    const composer = screen.getByRole('textbox', { name: '消息内容' }).closest('section[aria-label="消息输入区域"]')!
    expect(guidancePreview).toBeInTheDocument()
    expect(firstCard.closest('.messages')).toBeNull()
    expect(guidancePreview.compareDocumentPosition(composer) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(screen.queryByRole('button', { name: '展开跟进消息' })).not.toBeInTheDocument()

    streamController.enqueue(encoder.encode('event: guidance_applied\ndata: {"type":"guidance_applied","metadata":{"guidance":["先检查目录"]}}\n\n'))
    expect(await screen.findByText('智能体已读取该引导并继续运行')).toBeInTheDocument()
    streamController.enqueue(encoder.encode('event: text_delta\ndata: {"type":"text_delta","content":"目录已检查","response_id":"resp-1","item_id":"interim"}\n\n'))
    expect(await screen.findByText(assistantText('目录已检查'))).toBeVisible()

    fireEvent.change(screen.getByRole('textbox', { name: '消息内容' }), { target: { value: '结果放入临时区' } })
    fireEvent.keyDown(screen.getByRole('textbox', { name: '消息内容' }), { key: 'Enter' })
    fireEvent.click(screen.getByRole('button', { name: '展开跟进消息' }))
    fireEvent.click(screen.getByRole('button', { name: '本轮引导' }))
    await waitFor(() => expect(screen.getByText('结果放入临时区')).toBeInTheDocument())
    expect(screen.queryByText('先检查目录')).not.toBeInTheDocument()

    streamController.enqueue(encoder.encode('event: guidance_applied\ndata: {"type":"guidance_applied","metadata":{"guidance":["结果放入临时区"]}}\n\n'))
    streamController.enqueue(encoder.encode('event: text_delta\ndata: {"type":"text_delta","content":"任务完成","response_id":"resp-2","item_id":"final"}\n\n'))
    streamController.enqueue(encoder.encode('event: done\ndata: {"type":"done","usage":{"total_tokens":12},"metadata":{"status":"completed","guidance_count":2}}\n\n'))
    streamController.close()

    await screen.findByText('任务完成')
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止生成' })).not.toBeInTheDocument())
    const body = screen.getByText('任务完成').closest('.msg-body')!
    const cards = Array.from(body.children)
    expect(cards.map((element) => element.classList[0])).toEqual([
      'assistant-processing', 'assistant-response', 'assistant-turn-footer',
    ])
    expect(cards[0]).not.toBeVisible()
    expect(cards[1]).toHaveTextContent('任务完成')
    expect(cards[1]).toBeVisible()
    const toggle = within(body.parentElement!).getByRole('button', { name: '展开处理过程' })
    fireEvent.click(toggle)
    expect(cards[0]).toBeVisible()
    const process = Array.from(cards[0].children)
    expect(process.map((element) => element.classList[0])).toEqual([
      'guidance-message', 'assistant-response', 'guidance-message',
    ])
    expect(process[0]).toHaveTextContent('先检查目录')
    expect(process[1]).toHaveTextContent('目录已检查')
    expect(process[2]).toHaveTextContent('结果放入临时区')
    expect(within(cards[0] as HTMLElement).getAllByText('引导成功')).toHaveLength(2)
  })

  it('运行中支持只发送音频视频附件作为多模态引导', async () => {
    let streamController!: ReadableStreamDefaultController<Uint8Array>
    let guidanceBody: Record<string, unknown> | undefined
    let releaseGuidance!: () => void
    const guidanceGate = new Promise<void>((resolve) => { releaseGuidance = resolve })
    const encoder = new TextEncoder()
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    server.use(http.post('/api/runs/:runId/guidance', async ({ params, request }) => {
      guidanceBody = await request.json() as Record<string, unknown>
      await guidanceGate
      return HttpResponse.json({
        run_id: params.runId,
        status: 'accepted_current_run',
        queued: 1,
        guidance_id: guidanceBody.guidance_id,
      })
    }))
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) { streamController = controller },
      }), { headers: { 'Content-Type': 'text/event-stream' } })
    }))

    renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(composer, { target: { value: '开始长任务' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await screen.findByRole('button', { name: '停止生成' })

    const fileInput = document.querySelector<HTMLInputElement>('input[type="file"]')
    fireEvent.change(fileInput!, { target: { files: [
      new File(['audio'], 'voice.mp3', { type: 'audio/mpeg' }),
      new File(['video'], 'clip.mp4', { type: 'video/mp4' }),
    ] } })
    expect(await screen.findByLabelText('待发送附件：voice.mp3')).toBeInTheDocument()
    expect(composer).toBeEnabled()
    fireEvent.keyDown(composer, { key: 'Enter', ctrlKey: true })

    await waitFor(() => expect(guidanceBody).toMatchObject({
      guidance: '',
      uploaded_files: ['voice.mp3', 'clip.mp4'],
    }))
    expect(screen.queryByLabelText('待发送附件：voice.mp3')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('待发送附件：clip.mp4')).not.toBeInTheDocument()
    releaseGuidance()
    await waitFor(() => expect(screen.getByText('voice.mp3')).toBeInTheDocument())
    expect(screen.getByText('clip.mp4')).toBeInTheDocument()
    expect(screen.getByRole('img', { name: '音频缩略图' })).toBeInTheDocument()
    expect(screen.getByRole('img', { name: '视频缩略图' })).toBeInTheDocument()
    const guidanceId = String(guidanceBody?.guidance_id || '')
    streamController.enqueue(encoder.encode(`event: guidance_applied\ndata: ${JSON.stringify({
      type: 'guidance_applied',
      metadata: { guidance: ['附件引导：voice.mp3、clip.mp4'], guidance_details: [{ id: guidanceId }] },
    })}\n\n`))
    streamController.enqueue(encoder.encode('event: done\ndata: {"type":"done","metadata":{"committed":true,"guidance_count":1}}\n\n'))
    streamController.close()

    expect(await screen.findByText('引导成功')).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByLabelText('待发送附件：voice.mp3')).not.toBeInTheDocument())
  })

  it('上轮响应已结束但工具仍占用会话时，批准须等工具退出且不会自动提交', async () => {
    const plan = {
      plan_id: 'plan_12345678', title: '等待工具收尾', description: '', status: 'pending',
      auto_accept: false, reminder: '', source: 'web', session_id: 's1', current_step: '',
      revision: 1, created_at: '', updated_at: '', progress: { completed: 0, total: 0, percent: 0 }, steps: [],
    }
    const terminal = { type: 'done', metadata: { committed: true, status: 'partial', stop_reason: 'task_plan_approval_required', task_plan_id: plan.plan_id } }
    const requests: Array<{ run_id: string; prompt: string; plan_id?: string }> = []
    let toolLive = true
    let releaseCheck!: () => void
    const checking = new Promise<void>(resolve => { releaseCheck = resolve })
    server.use(
      http.get('/api/users/kesepain/tasks', () => HttpResponse.json({
        user: 'kesepain', summary: { active_plans: 0, waiting_plans: 1, enabled_crons: 0, completed_plans: 0 },
        plans: requests.length ? [plan] : [], cron_tasks: [], executions: [],
      })),
      http.get('/api/users/kesepain/sessions/s1/run', async () => {
        const runId = requests.length === 1 ? requests[0].run_id : ''
        if (!runId) return HttpResponse.json({ run: null })
        await checking
        return HttpResponse.json({
          run: { run_id: runId, user: 'kesepain', source: 'web', session_id: 's1', cursor: 1,
            history_seq: 0, events: [], finished: true, stopping: false, snapshot_incomplete: false, terminal },
          ...(toolLive ? { execution: { status: 'active', blockers: { tool_live: 1 } } } : {}),
        })
      }),
      http.post('/api/chat', async ({ request }) => {
        const body = await request.json() as typeof requests[number]
        requests.push(body)
        const event = body.plan_id ? { type: 'done', metadata: { status: 'completed', committed: true } } : terminal
        return new HttpResponse(`event: done\ndata: ${JSON.stringify(event)}\n\n`, {
          headers: { 'Content-Type': 'text/event-stream' },
        })
      }),
    )
    renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' })
    await waitFor(() => expect(composer).toBeEnabled())
    fireEvent.change(composer, { target: { value: '准备测试计划' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    try {
      await screen.findByText('正在核对会话状态…')
      expect(screen.getByRole('button', { name: '批准执行' })).toBeDisabled()
    } finally {
      releaseCheck()
    }

    await screen.findByText('上一轮还在收尾，结束后可以继续执行。')
    const approve = screen.getByRole('button', { name: '批准执行' })
    expect(approve).toBeDisabled()
    fireEvent.click(approve)
    expect(requests).toHaveLength(1)

    toolLive = false
    await waitFor(() => expect(approve).toBeEnabled(), { timeout: 7000 })
    expect(requests).toHaveLength(1)
    fireEvent.click(approve)
    await waitFor(() => expect(requests).toHaveLength(2))
    expect(requests[1]).toMatchObject({ plan_id: plan.plan_id, prompt: '' })
  })

  it.each(['paused', 'pending'])('从 %s 计划卡片启动且没有用户正文时，历史刷新不重复实时工具和思考', async (status) => {
    const plan = {
      plan_id: 'plan_12345678', title: '无正文续跑验收', description: '验证实时与历史交接',
      status, auto_accept: false, reminder: '', source: 'web', session_id: 's1',
      current_step: 'step_1', revision: 2, created_at: '', updated_at: '',
      progress: { completed: 0, total: 1, percent: 0 },
      steps: [{ step_id: 'step_1', title: '核对执行结果', description: '', status: 'pending',
        depends_on: [], critical: true, tool_name: '', started_at: '', finished_at: '' }],
    }
    const tools = [
      { call_id: 'plan-time', name: 'get_current_time', arguments: { format: 'iso' } },
      { call_id: 'plan-step', name: 'task_plan',
        arguments: { action: 'step_done', plan_id: plan.plan_id, step_id: 'step_1' } },
    ]
    const requests: Array<{ prompt: string; plan_id: string }> = []
    let started = false
    let closed = false
    let streamController!: ReadableStreamDefaultController<Uint8Array>
    const encoder = new TextEncoder()
    server.use(
      http.get('/api/users/kesepain/tasks', () => HttpResponse.json({
        user: 'kesepain', summary: { active_plans: 1, waiting_plans: 0, enabled_crons: 0, completed_plans: 0 },
        plans: [{ ...plan, status: started ? closed ? 'completed' : 'running' : status,
          revision: closed ? 4 : started ? 3 : plan.revision }],
        cron_tasks: [], executions: [],
      })),
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [
          { role: 'user', content: '创建验收计划' },
          { role: 'assistant', content: '计划已经创建', level: 'interim' },
          ...(started ? [
            { role: 'user' as const, content: `【任务计划连续执行】\n计划 ID：${plan.plan_id}` },
            { role: 'assistant' as const, content: closed ? '续跑已完成' : '', level: closed ? 'final' as const : 'interim' as const },
          ] : []),
        ],
        integrations: [
          { integration_number: 1, task_plan_id: plan.plan_id, task_plan_stage: 'creation',
            usage: { prompt_tokens: 10, completion_tokens: 2 } },
          ...(started ? [{ integration_number: 2, response_closed: closed, tool_calls: 2,
            task_plan_id: plan.plan_id, task_plan_stage: 'execution' as const,
            usage: { input_tokens: 20, output_tokens: 10, provider_request_count: 3 },
            ...(closed ? { task_plan_total: { elapsed_ms: 100, usage: { prompt_tokens: 30, completion_tokens: 12, provider_request_count: 3 } } } : {}),
          }] : []),
        ],
        integration_traces: started ? [{ integration_number: 2, reasoning: '续跑思考',
          tools: tools.map(tool => ({ ...tool, status: 'completed',
            arguments_text: JSON.stringify(tool.arguments), result_text: '{"ok":true}' })) }] : [],
        pagination: { integration_count: started ? 2 : 1 },
      }))),
    )
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      requests.push(JSON.parse(String(init?.body)))
      started = true
      return new Response(new ReadableStream<Uint8Array>({
        start(controller) { streamController = controller },
      }), { headers: { 'Content-Type': 'text/event-stream' } })
    }))

    const app = renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('计划已经创建')
    expect(screen.queryByRole('group', { name: /运行统计/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '复制智能体回复' })).not.toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: '消息内容' })).toHaveValue('')
    const start = await screen.findByRole('button', { name: status === 'paused' ? '继续执行' : '批准执行' })
    await waitFor(() => expect(start).toBeEnabled())
    fireEvent.click(start)
    await waitFor(() => expect(requests).toHaveLength(1))
    try {
      expect(requests[0]).toMatchObject({ prompt: '', plan_id: plan.plan_id })
      const events = [
        { type: 'reasoning_delta', content: '续跑思考' },
        ...tools.flatMap(tool => [
          { type: 'tool_call_start', tool_call_id: tool.call_id, tool_name: tool.name, arguments: tool.arguments },
          { type: 'tool_call_result', tool_call_id: tool.call_id, tool_name: tool.name,
            result: { ok: true }, metadata: { status: 'completed' } },
        ]),
      ]
      streamController.enqueue(encoder.encode(events.map(event =>
        `event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`).join('')))
      await screen.findByRole('button', { name: '停止生成' })
      await act(async () => {
        await app.client.invalidateQueries({ queryKey: ['tasks', 'kesepain'] })
        await app.client.invalidateQueries({ queryKey: ['history', 'kesepain', 's1'] })
      })
      await waitFor(() => expect(app.client.getQueryData<{ pages: Array<{ pagination: { integration_count: number } }> }>(
        ['history', 'kesepain', 's1'],
      )?.pages[0].pagination.integration_count).toBe(2))
      expect(screen.getAllByText('get_current_time', { exact: true })).toHaveLength(1)
      expect(screen.getAllByText('task_plan', { exact: true })).toHaveLength(1)
      const reasoning = await screen.findByText(reasoningText('续跑思考'))
      expect(reasoning.closest('.msg.is-assistant')).toBe(screen.getByText('计划已经创建').closest('.msg.is-assistant'))
      expect(screen.queryByRole('group', { name: /运行统计/ })).not.toBeInTheDocument()
      expect(screen.queryByText(/【任务计划连续执行】/)).not.toBeInTheDocument()
    } finally {
      closed = true
      streamController.enqueue(encoder.encode(
        'event: done\ndata: {"type":"done","metadata":{"committed":true,"status":"completed","text":"续跑已完成"}}\n\n',
      ))
      streamController.close()
    }
    await screen.findByRole('button', { name: '发送' })
    // The composer unlocks before the visible tail is replaced by persisted history.
    await waitFor(() => {
      expect(screen.getByText(assistantText('续跑已完成'))).toBeInTheDocument()
      expect(screen.getAllByText('get_current_time', { exact: true })).toHaveLength(1)
      expect(screen.getAllByText('task_plan', { exact: true })).toHaveLength(1)
      expect(screen.getAllByRole('group', { name: /运行统计/ })).toHaveLength(1)
      const usage = screen.getByRole('group', { name: '任务计划运行统计' })
      expect(within(usage).getByText('30')).toBeInTheDocument()
      expect(screen.getAllByRole('button', { name: '复制智能体回复' })).toHaveLength(1)
    })
    expect(requests).toHaveLength(1)
  })

  it('任务计划和引导按归档顺序显示，Token 统计保留在正文下方', async () => {
    const pendingPlan = {
      plan_id: 'plan_12345678', title: '终态归档验收', description: '验证计划卡片位置', status: 'pending', auto_accept: false,
      reminder: '', source: 'web', session_id: 's1', current_step: 'step_1', revision: 1, created_at: '', updated_at: '',
      progress: { completed: 0, total: 1, percent: 0 },
      steps: [{ step_id: 'step_1', title: '执行验收', description: '', status: 'pending', depends_on: [], critical: true, tool_name: '', started_at: '', finished_at: '' }],
    }
    const completedPlan = {
      ...pendingPlan,
      status: 'completed', revision: 4,
      progress: { completed: 1, total: 1, percent: 100 },
      steps: [{ ...pendingPlan.steps[0], status: 'completed', finished_at: '2026-07-26T12:00:00+08:00' }],
    }
    server.use(
      http.get('/api/users/kesepain/tasks', () => HttpResponse.json({
        user: 'kesepain', summary: { active_plans: 0, waiting_plans: 0, enabled_crons: 0, completed_plans: 1 },
        plans: [completedPlan], cron_tasks: [], executions: [],
      })),
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [
          { role: 'user', content: '创建任务计划' },
          { role: 'assistant', content: '计划已生成。请先备份配置；这一步不能跳过。', level: 'interim' },
          { role: 'user', content: '【任务计划连续执行】\n计划 ID：plan_12345678\n起始步骤：step_1' },
          { role: 'assistant', content: '任务计划执行完成。' },
        ],
        integrations: [
          { integration_number: 1, task_plan_id: pendingPlan.plan_id, task_plan_stage: 'creation',
            usage: { prompt_tokens: 10, completion_tokens: 2 }, elapsed_ms: 10, tool_calls: 1, guidance: [] },
          { integration_number: 2, task_plan_id: pendingPlan.plan_id, task_plan_stage: 'execution',
            usage: { prompt_tokens: 20, completion_tokens: 4 }, elapsed_ms: 20, tool_calls: 1, guidance: ['执行时补充说明'],
            task_plan_total: { usage: { prompt_tokens: 30, completion_tokens: 6 }, elapsed_ms: 30 } },
        ],
        integration_traces: [{
          integration_number: 1, reasoning: '', tools: [{
            call_id: 'create-plan', name: 'subagent_dispatch', status: 'completed', elapsed_ms: 5,
            arguments_text: '{}', arguments_truncated: false,
            result_text: JSON.stringify({ ok: true, result: { plan: pendingPlan } }), result_truncated: false,
          }],
        }],
        pagination: { limit: 20, integration_count: 2, first_integration_number: 1, last_integration_number: 2, has_more_before: false, next_before: null },
      }))),
    )

    renderApp('/chat?user=kesepain&session=s1')
    const planCard = await screen.findByLabelText('已创建任务计划：终态归档验收')
    expect(screen.getAllByLabelText('已创建任务计划：终态归档验收')).toHaveLength(1)
    expect(screen.queryByLabelText('任务计划：终态归档验收')).not.toBeInTheDocument()
    const executionTurn = screen.getByText('任务计划执行完成。').closest('.msg.is-assistant')
    expect(executionTurn).not.toBeNull()
    expect(executionTurn).toContainElement(planCard)
    const usage = within(executionTurn as HTMLElement).getByRole('group', { name: '任务计划运行统计' })
    expect(screen.getAllByRole('group', { name: /运行统计/ })).toHaveLength(1)
    const guidance = within(executionTurn as HTMLElement).getByText('执行时补充说明').closest<HTMLElement>('.guidance-message')
    if (!guidance) throw new Error('expected archived guidance card')
    const body = executionTurn!.querySelector('.msg-body')!
    const cards = Array.from(body.children)
    expect(cards.map((element) => element.classList[0])).toEqual([
      'assistant-processing', 'assistant-response', 'task-plan-record', 'assistant-turn-footer',
    ])
    expect(cards[0]).toContainElement(guidance)
    expect(guidance).not.toBeVisible()
    expect(cards[1]).toHaveTextContent('任务计划执行完成。')
    expect(cards[1]).not.toContainElement(usage)
    expect(cards[2]).toBe(planCard)
    expect(planCard).toBeVisible()
    expect(cards[3]).toContainElement(usage)
    fireEvent.click(within(executionTurn as HTMLElement).getByRole('button', { name: '展开处理过程' }))
    expect(guidance).toBeVisible()
    expect(screen.getByText('计划已生成。请先备份配置；这一步不能跳过。')).toBeVisible()
  })

  it('本轮引导入口关闭后保留消息并自动作为下一轮发送', async () => {
    let firstStreamController!: ReadableStreamDefaultController<Uint8Array>
    let chatRequestCount = 0
    let secondPrompt = ''
    let secondUploadedFiles: string[] = []
    const encoder = new TextEncoder()
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    server.use(
      http.post('/api/runs/:runId/guidance', ({ params }) => HttpResponse.json({
        run_id: params.runId,
        status: 'queued_next_turn',
        queued: 0,
      })),
    )
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      chatRequestCount += 1
      if (chatRequestCount === 1) {
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) { firstStreamController = controller },
        }), { headers: { 'Content-Type': 'text/event-stream' } })
      }
      const body = JSON.parse(String(init?.body || '{}')) as { prompt?: string; uploaded_files?: string[] }
      secondPrompt = String(body.prompt || '')
      secondUploadedFiles = body.uploaded_files || []
      return new Response('event: text_delta\ndata: {"type":"text_delta","content":"第二轮已收到"}\n\nevent: done\ndata: {"type":"done","metadata":{"committed":true}}\n\n', { headers: { 'Content-Type': 'text/event-stream' } })
    }))

    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(screen.getByRole('textbox', { name: '消息内容' }), { target: { value: '第一轮任务' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(chatRequestCount).toBe(1))

    const fileInput = document.querySelector<HTMLInputElement>('input[type="file"]')
    fireEvent.change(fileInput!, { target: { files: [new File(['audio'], 'queued.mp3', { type: 'audio/mpeg' })] } })
    expect(await screen.findByLabelText('待发送附件：queued.mp3')).toBeInTheDocument()
    fireEvent.change(screen.getByRole('textbox', { name: '消息内容' }), { target: { value: '作为第二轮继续处理' } })
    fireEvent.keyDown(screen.getByRole('textbox', { name: '消息内容' }), { key: 'Enter' })
    fireEvent.click(screen.getByRole('button', { name: '展开跟进消息' }))
    fireEvent.click(screen.getByRole('button', { name: '本轮引导' }))
    fireEvent.click(await screen.findByRole('button', { name: '展开跟进消息' }))
    expect(await screen.findByText('已排队到下一轮')).toBeInTheDocument()
    expect(screen.getByText('作为第二轮继续处理')).toBeInTheDocument()

    firstStreamController.enqueue(encoder.encode('event: done\ndata: {"type":"done","metadata":{"committed":true}}\n\n'))
    firstStreamController.close()

    await waitFor(() => expect(chatRequestCount).toBe(2))
    expect(secondPrompt).toBe('作为第二轮继续处理')
    expect(secondUploadedFiles).toEqual(['queued.mp3'])
    expect(await screen.findByText('第二轮已收到')).toBeInTheDocument()
    expect(screen.queryByText('已排队到下一轮')).not.toBeInTheDocument()
  })

  it('下一轮自动发送失败后允许取消待重发消息', async () => {
    let firstStreamController!: ReadableStreamDefaultController<Uint8Array>
    let chatRequestCount = 0
    const encoder = new TextEncoder()
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    server.use(
      http.post('/api/runs/:runId/guidance', ({ params }) => HttpResponse.json({
        run_id: params.runId,
        status: 'queued_next_turn',
        queued: 0,
      })),
    )
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      chatRequestCount += 1
      if (chatRequestCount === 1) {
        return new Response(new ReadableStream<Uint8Array>({
          start(controller) { firstStreamController = controller },
        }), { headers: { 'Content-Type': 'text/event-stream' } })
      }
      return HttpResponse.json({ error: { message: '网关连接已断开' } }, { status: 502 })
    }))

    renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(composer, { target: { value: '第一轮任务' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(chatRequestCount).toBe(1))

    fireEvent.change(composer, { target: { value: '你给修一下网关' } })
    fireEvent.keyDown(composer, { key: 'Enter' })
    fireEvent.click(screen.getByRole('button', { name: '展开跟进消息' }))
    fireEvent.click(screen.getByRole('button', { name: '本轮引导' }))
    firstStreamController.enqueue(encoder.encode('event: done\ndata: {"type":"done","metadata":{"committed":true}}\n\n'))
    firstStreamController.close()

    fireEvent.click(await screen.findByRole('button', { name: '展开跟进消息' }))
    expect(await screen.findByText('自动发送失败')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '取消' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '重新发送' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '取消' }))

    await waitFor(() => expect(screen.queryByText('自动发送失败')).not.toBeInTheDocument())
    expect(screen.getByText('你给修一下网关')).toBeInTheDocument()
    expect(screen.getByRole('textbox', { name: '消息内容' })).toBeEnabled()
    expect(chatRequestCount).toBe(2)
  })

  it('保存并创建新对话时不在前台同步等待记忆提取', async () => {
    let extractedSession = ''
    server.use(
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [
          { id: 'u1', role: 'user', content: '需要记住的内容' },
          { id: 'a1', role: 'assistant', content: '已经记录' },
        ],
        integrations: [], integration_traces: [],
      }))),
      http.post('/api/users/kesepain/sessions/:sessionId/extract-memory', ({ params }) => {
        extractedSession = String(params.sessionId)
        return HttpResponse.json({
          status: 'completed', user: 'kesepain', source: 'web',
          session_id: params.sessionId, integration_number: 1, candidates: 1,
          extraction: { status: 'completed', candidate_count: 1 },
        })
      }),
    )
    const { getSearch } = renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('已经记录')

    runConversationCommand(/保存此对话，创建新对话/)

    await waitFor(() => expect(getSearch()).toBe('?user=kesepain&session=conv_new_session'))
    expect(extractedSession).toBe('')
  })

  it('保存新建期间可立即切换侧栏且新会话只更新当前页面参数', async () => {
    let releaseClose!: () => void
    let markCloseStarted!: () => void
    const closeGate = new Promise<void>((resolve) => { releaseClose = resolve })
    const closeStarted = new Promise<void>((resolve) => { markCloseStarted = resolve })
    server.use(
      http.post('/api/users/kesepain/sessions/s1/close', async () => {
        markCloseStarted()
        await closeGate
        return HttpResponse.json({
          user: 'kesepain', source: 'web', session_id: 's1', closed: true,
          memory: { status: 'queued', reason: 'queued', integration_count: 1, processed_seq: 0 },
          session: { ...session('s1', '旧对话', 1), state: 'closed' },
        })
      }),
    )
    const { getSearch, getPathname } = renderApp('/chat?user=kesepain&session=s1')
    await screen.findByRole('textbox', { name: '消息内容' })

    runConversationCommand(/保存此对话，创建新对话/)
    await closeStarted
    fireEvent.click(screen.getByRole('link', { name: /^配置$/ }))

    expect(await screen.findByRole('heading', { name: '配置' })).toBeInTheDocument()
    expect(getPathname()).toBe('/settings')
    expect(getSearch()).not.toContain('session=s1')

    releaseClose()
    await waitFor(
      () => expect(getSearch()).toContain('session=conv_new_session'),
      { timeout: 10_000 },
    )
    expect(getPathname()).toBe('/settings')
  }, 15_000)

  it('清空当前对话会删除归档并进入新对话', async () => {
    let deletedSession = ''
    const nativeConfirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    server.use(
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [{ role: 'user', content: '待清空问题' }, { role: 'assistant', content: '待清空回答' }],
        integrations: [], integration_traces: [],
      }))),
      http.delete('/api/users/kesepain/sessions/:sessionId', ({ params }) => {
        deletedSession = String(params.sessionId)
        return HttpResponse.json({ user: 'kesepain', source: 'web', session_id: params.sessionId, deleted: true })
      }),
    )
    const { getSearch } = renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('待清空回答')

    runConversationCommand(/清空此对话/)

    const dialog = screen.getByRole('alertdialog', { name: '清空此对话？' })
    expect(deletedSession).toBe('')
    expect(nativeConfirm).not.toHaveBeenCalled()
    fireEvent.click(within(dialog).getByRole('button', { name: '确认清空' }))
    await waitFor(() => expect(deletedSession).toBe('s1'))
    await waitFor(() => expect(getSearch()).toBe('?user=kesepain&session=conv_new_session'))
  })

  it('清空确认可以取消或 Escape 关闭，不发删除请求且保留草稿', async () => {
    let deletes = 0
    server.use(http.delete('/api/users/kesepain/sessions/s1', () => { deletes += 1; return HttpResponse.json({ deleted: true }) }))
    const { getSearch } = renderApp('/chat?user=kesepain&session=s1')
    const input = await screen.findByRole('textbox', { name: '消息内容' })
    fireEvent.change(input, { target: { value: '保留草稿' } })
    runConversationCommand(/清空此对话/)
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: '取消' }))
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
    runConversationCommand(/清空此对话/)
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
    expect(deletes).toBe(0)
    expect(getSearch()).toContain('session=s1')
    expect(input).toHaveValue('保留草稿')
  })

  it('清空执行期间连点只删除一次，禁止取消', async () => {
    let deletes = 0
    server.use(http.delete('/api/users/kesepain/sessions/s1', async () => {
      deletes += 1
      await delay(150)
      return HttpResponse.json({ deleted: true })
    }))
    const { getSearch } = renderApp('/chat?user=kesepain&session=s1')
    await screen.findByRole('textbox', { name: '消息内容' })
    await waitFor(() => expect(screen.getByTitle('模型与思考档位')).toHaveTextContent('test-model'))
    runConversationCommand(/清空此对话/)
    const dialog = screen.getByRole('alertdialog')
    const confirm = within(dialog).getByRole('button', { name: '确认清空' })
    fireEvent.click(confirm)
    fireEvent.click(confirm)
    expect(within(dialog).getByRole('button', { name: '取消' })).toBeDisabled()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(dialog).toBeInTheDocument()
    await waitFor(() => expect(getSearch()).toContain('session=conv_new_session'))
    expect(deletes).toBe(1)
  })

  it('删除成功后新建失败可见，重试不会重复删除原会话', async () => {
    let deletes = 0
    let creates = 0
    server.use(
      http.delete('/api/users/kesepain/sessions/s1', () => { deletes += 1; return HttpResponse.json({ deleted: true }) }),
      http.get('/api/users/kesepain/sessions/active', () => HttpResponse.json({ user: 'kesepain', session: null })),
      http.post('/api/users/kesepain/sessions', () => {
        creates += 1
        return creates === 1 ? HttpResponse.json({ error: { message: '隔离新建失败' } }, { status: 500 })
          : HttpResponse.json({ user: 'kesepain', session: { session_id: 'retry_clear_new', integration_count: 0 }, created: true })
      }),
    )
    const { getSearch } = renderApp('/chat?user=kesepain&session=s1')
    await screen.findByRole('textbox', { name: '消息内容' })
    await waitFor(() => expect(screen.getByTitle('模型与思考档位')).toHaveTextContent('test-model'))
    runConversationCommand(/清空此对话/)
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: '确认清空' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('新对话创建失败')
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: '重试创建新对话' }))
    await waitFor(() => expect(getSearch()).toContain('session=retry_clear_new'))
    expect(deletes).toBe(1)
    expect(creates).toBe(2)
  })

  it('其他页面仍在使用对话时清空返回 409 并恢复原会话', async () => {
    server.use(
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [{ role: 'user', content: '共享问题' }, { role: 'assistant', content: '共享回答' }],
        integrations: [], integration_traces: [],
      }))),
      http.delete('/api/users/kesepain/sessions/s1', () => HttpResponse.json({
        error: { code: 'conflict', message: '该对话正在其他页面中使用，暂时不能删除' },
      }, { status: 409 })),
    )
    const { getSearch } = renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('共享回答')

    runConversationCommand(/清空此对话/)

    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: '确认清空' }))
    expect(await screen.findByText('该对话正在其他页面中使用，暂时不能删除')).toBeInTheDocument()
    await waitFor(() => expect(getSearch()).toContain('session=s1'))
  })

  it('上下文窗口抽屉展示七组真实聚合统计', async () => {
    renderApp('/chat?user=kesepain&session=s1')
    const contextUsage = screen.getByRole('button', { name: '查看上下文用量' })
    await waitFor(() => expect(contextUsage).toHaveAttribute('title', expect.stringContaining('22.4K / 120K')))
    expect(document.querySelector('.reference-round-stat, .reference-round-bubble')).toBeNull()
    fireEvent.click(contextUsage)
    const contextUsageDialog = screen.getByRole('dialog', { name: '上下文用量' })
    expect(contextUsageDialog).toHaveTextContent('~22.4K / 120K')
    expect(contextUsageDialog).toHaveTextContent('系统提示词')
    expect(contextUsageDialog).toHaveTextContent('工具定义')
    expect(contextUsageDialog).toHaveTextContent('历史对话')
    expect(within(contextUsageDialog).getByText('Token 总命中率').closest('div')).toHaveTextContent('80.00%')
    fireEvent.keyDown(document, { key: 'Escape' })

    fireEvent.click(await screen.findByTitle('查看上下文与运行状态'))

    expect(screen.getByText('Token 占用概览')).toBeInTheDocument()
    expect(screen.getByText('数据注入策略')).toBeInTheDocument()
    expect(screen.getByLabelText('感知数据注入情况：动态注入')).toBeInTheDocument()
    expect(screen.getByLabelText('拓展数据注入情况：动态注入')).toBeInTheDocument()
    expect(screen.getByText('对话统计')).toBeInTheDocument()
    expect(screen.getByText('任务与定时')).toBeInTheDocument()
    expect(screen.getByText('工具与子智能体')).toBeInTheDocument()
    expect(screen.getByText('知识库状态')).toBeInTheDocument()
    expect(screen.getAllByText('外部消息').length).toBeGreaterThan(0)
    expect(screen.getByText('拓展与感知')).toBeInTheDocument()
    const cacheHitMetric = screen.getByText('Token 总命中率').closest('.context-metric')
    expect(cacheHitMetric).toHaveTextContent('80%')
    expect(cacheHitMetric).toHaveTextContent('当前对话空间累计')
    expect(screen.getAllByText('18.67%').length).toBeGreaterThan(0)
    expect(screen.queryByText('知识图谱')).not.toBeInTheDocument()
    expect(document.querySelector('.context-drawer-body')).toHaveClass('drawer-body')
  })

  it('上下文占用和缓存命中率随运行事件实时刷新，切换会话不串线', async () => {
    server.use(http.get('/api/users/kesepain/sessions/s2/history', () => HttpResponse.json(cardHistory({
      user: 'kesepain', source: 'web', session_id: 's2',
      messages: [], integrations: [], integration_traces: [],
    }))))
    const interceptedFetch = globalThis.fetch.bind(globalThis)
    let controller: ReadableStreamDefaultController<Uint8Array> | undefined
    let overviewReads = 0
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      if (url.includes('/overview')) overviewReads += 1
      if (!url.endsWith('/api/chat')) return interceptedFetch(input, init)
      return new Response(new ReadableStream<Uint8Array>({ start(value) { controller = value } }), {
        headers: { 'Content-Type': 'text/event-stream' },
      })
    }))
    const app = renderApp('/chat?user=kesepain&session=s1')
    await screen.findByRole('button', { name: '缓存命中 80.00%' })
    fireEvent.change(screen.getByRole('textbox', { name: '消息内容' }), { target: { value: '长任务' } })
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(controller).toBeDefined())
    const initialReads = overviewReads
    const emitContextWindow = async () => {
      await act(async () => {
        controller!.enqueue(new TextEncoder().encode(`event: context_window\ndata: ${JSON.stringify({
          type: 'context_window',
          metadata: { context_snapshot: {
            available: true, source: 'cardstream', measurement: 'local_estimate',
            captured_at: '2026-11-07T00:00:00Z', system_prompt_tokens: 30000,
            tool_schema_tokens: 5000, conversation_tokens: 20000, summary_tokens: 4000,
            other_tokens: 1000, total_tokens: 60000, capacity_tokens: 200000,
            input_limit_tokens: 120000, compression_threshold: 96000, input_limit_source: 'max_input_tokens',
            context_window_tokens: 200000, context_window_source: 'model',
            output_reserve_tokens: 10000, request_output_limit_tokens: 140000,
            capability_unknown: false, compression_ratio: .3, compression_target_tokens: 7200,
            percent: 30, cards_active: 5, last_seq: 12,
          } },
        })}\n\n`))
      })
    }
    const emitRate = async (rate: number | null) => {
      await act(async () => {
        controller!.enqueue(new TextEncoder().encode(`event: usage\ndata: ${JSON.stringify({
          type: 'usage', usage: { input_tokens: 100 }, metadata: { session_cache_hit_rate: rate },
        })}\n\n`))
      })
    }
    try {
      const overviewKey = ['overview', 'kesepain', 's1']
      const staleOverview = app.client.getQueryData(overviewKey)
      let releaseStaleOverview!: () => void
      const staleRefresh = app.client.fetchQuery({
        queryKey: overviewKey,
        queryFn: () => new Promise((resolve) => { releaseStaleOverview = () => resolve(staleOverview) }),
      }).catch(() => undefined)
      await emitContextWindow()
      expect(app.client.getQueryData(overviewKey)).toMatchObject({
        context_snapshot: {
          total_tokens: 60000, percent: 30, input_limit_tokens: 120000,
          request_output_limit_tokens: 140000, capability_unknown: false,
          output_reserve_tokens: 10000, context_window_tokens: 200000,
        },
        context_window: {
          tokens: {
            total_tokens: 60000, percent: 30, system_prompt_tokens: 30000, compression_threshold: 96000,
            request_output_limit_tokens: 140000, capability_unknown: false, compression_ratio: .3,
          },
          conversation: { cards_active: 5, last_seq: 12 },
        },
      })
      await emitRate(0.7532)
      expect(await screen.findByRole('button', { name: '缓存命中 75.32%' })).toBeInTheDocument()
      await act(async () => {
        releaseStaleOverview()
        await staleRefresh
      })
      expect(app.client.getQueryData(overviewKey)).toMatchObject({ context: { usage: { cache_hit_rate: 0.7532 } } })
      expect(app.client.getQueryData(overviewKey)).toMatchObject({
        context_snapshot: { total_tokens: 60000, percent: 30 },
      })
      fireEvent.click(screen.getByRole('button', { name: '查看上下文用量' }))
      expect(within(screen.getByRole('dialog', { name: '上下文用量' }))
        .getByRole('progressbar')).toHaveAttribute('aria-valuenow', '30')
      fireEvent.keyDown(document, { key: 'Escape' })
      fireEvent.click(screen.getByTitle('查看上下文与运行状态'))
      expect(screen.getByText('容量上限').closest('.context-metric')).toHaveTextContent('200K')
      expect(screen.getByText('有效输入上限').closest('.context-metric')).toHaveTextContent('120K')
      expect(screen.getByText('压缩阈值').closest('.context-metric')).toHaveTextContent('96.0K')
      fireEvent.keyDown(document, { key: 'Escape' })
      expect(screen.getByRole('button', { name: '缓存命中 75.32%' })).toBeInTheDocument()
      expect(screen.getByRole('button', { name: '停止生成' })).toBeInTheDocument()
      fireEvent.click(screen.getByRole('button', { name: '缓存命中 75.32%' }))
      expect(screen.getByRole('dialog', { name: '上下文用量' })).toHaveTextContent('75.32%')
      fireEvent.keyDown(document, { key: 'Escape' })
      await emitRate(0)
      expect(await screen.findByRole('button', { name: '缓存命中 0.00%' })).toBeInTheDocument()
      await emitRate(null)
      expect(await screen.findByRole('button', { name: '缓存命中 —' })).toBeInTheDocument()
      expect(overviewReads).toBe(initialReads)

      app.navigate('/chat?user=kesepain&session=s2')
      await screen.findByRole('button', { name: '缓存命中 80.00%' })
      await emitRate(0.92)
      expect(screen.getByRole('button', { name: '缓存命中 80.00%' })).toBeInTheDocument()
      expect(app.client.getQueryData(['overview', 'kesepain', 's1'])).toMatchObject({
        context: { usage: { cache_hit_rate: 0.92 } },
      })
    } finally {
      await act(async () => {
        controller!.enqueue(new TextEncoder().encode('event: done\ndata: {"type":"done","metadata":{"committed":true,"status":"completed"}}\n\n'))
        controller!.close()
      })
    }
  })

  it('压缩状态显示在顶栏上下文状态左侧，不再占用聊天输入框', async () => {
    useCompressionStatus.setState({
      entries: {
        [JSON.stringify(['kesepain', 's1'])]: {
          status: 'started',
          trigger: 'manual',
          historyTokensBefore: 0,
          historyTokensAfter: 0,
          absorbedCards: 0,
          content: '',
        },
      },
    })
    renderApp('/chat?user=kesepain&session=s1')

    const compressionStatus = await screen.findByText('正在压缩')
    const statusBubble = compressionStatus.closest('.compression-status')
    const contextStatus = screen.getByTitle('查看上下文与运行状态')
    if (!(statusBubble instanceof HTMLElement)) throw new Error('顶栏压缩状态未渲染')
    expect(statusBubble).toHaveClass('topbar-compression-status')
    expect(Boolean(statusBubble.compareDocumentPosition(contextStatus) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)
    expect(document.querySelector('.composer-inner .compression-status')).toBeNull()

    act(() => {
      useCompressionStatus.getState().setStatus('kesepain', 's1', {
        status: 'failed',
        trigger: 'manual',
        historyTokensBefore: 258555,
        historyTokensAfter: 0,
        absorbedCards: 12,
        content: '压缩总时限耗尽，原有上下文保持不变',
      })
    })
    expect(statusBubble).toHaveTextContent('压缩总时限耗尽，原有上下文保持不变')
    expect(statusBubble).not.toHaveTextContent('整理了 12 张历史卡片')
  })

  it('不以用户每日统计替代当前会话 Token 命中率，并移除顶栏命令面板重复入口', async () => {
    server.use(http.get('/api/users/kesepain/overview', ({ request }) => {
      const selectedSession = new URL(request.url).searchParams.get('session_id') || ''
      return HttpResponse.json({
        user: 'kesepain', session_id: selectedSession,
        context: { usage: { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, estimated: false, cache_hit_rate: null },
          limit: 120000, percent: 0, cards_active: 0, integration_count: 0, archived_rounds: 0, round_limit: 30 },
        provider: { type: 'kemo', model: 'test-model', configured: true },
        counts: { sessions: 1, knowledge_documents: 0, enabled_tools: 0, enabled_agents: 0, active_tasks: 0 },
        context_window: {
          tokens: { total_tokens: 0, capacity_tokens: 120000, percent: 0, source: 'unavailable', measurement: 'unknown' },
          conversation: { foreground_rounds: 0, archived_rounds: 0, total_tool_calls: 0, integration_count: 0, session_tool_calls: 0 },
          tasks: { active_plans: 0, waiting_crons: 0 }, capabilities: { tools_enabled: 0, tools_disabled: 0, agents_enabled: 0 },
          knowledge: { enabled: 0, disabled: 0 }, messages: { connected: 0 }, integrations: { expands: 0, senses: 0 },
          injection_policy: { expand: 'dynamic', perception: 'dynamic' },
        },
        context_snapshot: { available: false, source: 'unavailable', measurement: 'unknown', captured_at: '',
          system_prompt_tokens: 0, tool_schema_tokens: 0, conversation_tokens: 0, summary_tokens: 0, other_tokens: 0,
          total_tokens: 0, capacity_tokens: 120000, percent: 0, foreground_rounds: 0 },
        session_context_stats: { selected: true, foreground_rounds: 0, background_archived_rounds: 0, integration_count: 0, session_tool_calls: 0 },
        agents: [], summary_cache: { exists: false, covered_rounds: [], created_at: '', window: '' },
        runtime_host: { state: 'unmanaged', components: {} }, active_plan: null, activities: [],
      })
    }))
    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByRole('textbox', { name: '消息内容' })
    expect(screen.queryByRole('button', { name: '命令面板' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '打开斜杠指令和对话操作' })).not.toBeInTheDocument()
    fireEvent.click(await screen.findByTitle('查看上下文与运行状态'))
    const cacheHitMetric = screen.getByText('Token 总命中率').closest('.context-metric')
    expect(cacheHitMetric).toHaveTextContent('—')
    expect(cacheHitMetric).not.toHaveTextContent('45.2%')
  })

  it('主动滚到末尾满两秒才恢复跟随，离开底部或内容变高要重新计时', async () => {
    server.use(http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
      user: 'kesepain', source: 'web', session_id: 's1',
      messages: [{ role: 'user', content: '末尾测试' }], integrations: [], integration_traces: [],
    }))))
    renderApp('/chat?user=kesepain&session=s1', <ChatPage />)
    await screen.findByText('末尾测试')
    const scroll = document.querySelector<HTMLElement>('.chat-scroll')!
    let height = 1000
    Object.defineProperties(scroll, { clientHeight: { value: 400 }, scrollHeight: { get: () => height } })
    const paused = () => screen.queryByText('继续跟随最新回复')
    const tick = (ms: number) => act(() => { vi.advanceTimersByTime(ms) })
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      fireEvent.wheel(scroll, { deltaY: -30 })
      scroll.scrollTop = 600
      fireEvent.scroll(scroll)
      tick(2100)
      expect(paused()).toBeVisible()
      const detail = document.createElement('pre')
      detail.style.overflowY = 'auto'
      Object.defineProperties(detail, { clientHeight: { value: 100 }, scrollHeight: { value: 300 } })
      scroll.append(detail)
      fireEvent.wheel(detail, { deltaY: 30 })
      tick(2100)
      expect(paused()).toBeVisible()
      detail.remove()
      fireEvent.wheel(scroll, { deltaY: 30 })
      tick(1600)
      scroll.scrollTop = 590
      fireEvent.scroll(scroll)
      tick(500)
      expect(paused()).toBeVisible()
      fireEvent.wheel(scroll, { deltaY: 30 })
      scroll.scrollTop = 600
      fireEvent.scroll(scroll)
      height += 100
      tick(2100)
      expect(paused()).toBeVisible()
      fireEvent.wheel(scroll, { deltaY: 100 })
      scroll.scrollTop = 700
      fireEvent.scroll(scroll)
      tick(1500)
      fireEvent.wheel(scroll, { deltaY: 30 })
      tick(499)
      expect(paused()).toBeVisible()
      tick(1)
      expect(paused()).toBeNull()
      expect(JSON.parse(localStorage.getItem('kemo-layout:kesepain')!).followLatest).toBe(true)
    } finally { vi.useRealTimers() }
  })

  it('完成 20 轮后跨页面回来，按消息恢复手动阅读位置，不被重新排版推回开头', async () => {
    const history = cardHistory({
      user: 'kesepain', session_id: 's1',
      messages: Array.from({ length: 20 }, (_, i) => [
        { role: 'user', content: `阅读问题${i + 1}` },
        { role: 'assistant', content: `阅读回答${i + 1}` },
      ]).flat(),
    })
    server.use(http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(history)))
    const path = '/chat?user=kesepain&session=s1'
    const app = renderApp(path, <ChatPage />, <div>其他页面</div>)
    await screen.findByText('阅读问题20')
    const box = () => document.querySelector<HTMLElement>('.chat-scroll')!
    const original = HTMLElement.prototype.getBoundingClientRect
    let shift = 0
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      if (this.classList.contains('chat-scroll')) return { top: 100, bottom: 700, height: 600 } as DOMRect
      if (!this.dataset.integrationNumber) return original.call(this)
      const top = 100 + (Number(this.dataset.integrationNumber) - 1) * 500 + shift - box().scrollTop
      return { top, bottom: top + 80, height: 80 } as DOMRect
    })
    const first = box()
    fireEvent.wheel(first, { deltaY: -500 })
    first.scrollTop = 8040
    fireEvent.scroll(first)
    await act(async () => { app.navigate('/settings?user=kesepain') })
    await screen.findByText('其他页面')
    expect(first.isConnected).toBe(false)
    shift = 180
    app.client.removeQueries({ queryKey: ['history', 'kesepain', 's1'] })
    await act(async () => { app.navigate(path) })
    await screen.findByText('阅读问题20')
    expect(box().scrollTop).toBe(8220)
    expect(screen.getByText('继续跟随最新回复')).toBeVisible()
  })

  it('跟随输出只响应纵向滚轮，刚抵达底部和切换页面都不擅自改动选择', async () => {
    const app = renderApp('/chat?user=kesepain&session=s1', <ChatPage />, <div>其他页面</div>)
    await screen.findByRole('textbox', { name: '消息内容' })
    const toggle = () => {
      if (!screen.queryByRole('switch', { name: '跟随最新输出' })) fireEvent.click(screen.getByTitle('界面比例'))
      return screen.getByRole('switch', { name: '跟随最新输出' })
    }
    const scroll = document.querySelector('.chat-scroll')!
    expect(toggle()).toHaveAttribute('aria-checked', 'true')
    fireEvent.wheel(scroll, { deltaX: 20 })
    fireEvent.wheel(scroll, { deltaY: -20, ctrlKey: true })
    expect(toggle()).toHaveAttribute('aria-checked', 'true')
    for (const deltaY of [1, -1]) {
      fireEvent.wheel(scroll, { deltaY })
      fireEvent.scroll(scroll)
      expect(toggle()).toHaveAttribute('aria-checked', 'false')
      fireEvent.click(toggle())
      expect(toggle()).toHaveAttribute('aria-checked', 'true')
    }
    await act(async () => { app.navigate('/settings?user=kesepain') })
    await screen.findByText('其他页面')
    expect(toggle()).toHaveAttribute('aria-checked', 'true')
    fireEvent.click(toggle())
    await act(async () => { app.navigate('/chat?user=kesepain&session=s1') })
    await screen.findByRole('textbox', { name: '消息内容' })
    expect(toggle()).toHaveAttribute('aria-checked', 'false')
    expect(JSON.parse(localStorage.getItem('kemo-layout:kesepain')!).followLatest).toBe(false)
  })

  it('字号和密度仍可调整，忽略旧版精简首页偏好', async () => {
    localStorage.setItem('kemo-layout:kesepain', JSON.stringify({ compactHome: true }))
    renderApp('/chat')
    await waitFor(() => expect(screen.getAllByText('kesepain').length).toBeGreaterThan(0))

    fireEvent.click(screen.getByTitle('界面比例'))
    expect(screen.getByText('界面字号')).toBeInTheDocument()
    const size = screen.getByRole('slider', { name: '界面字号' })
    fireEvent.change(size, { target: { value: '2' } })
    await waitFor(() => expect(document.documentElement.dataset.fontSize).toBe('large'))
    expect(size).toHaveAttribute('aria-valuetext', '大')
    const density = screen.getByRole('slider', { name: '界面密度' })
    fireEvent.change(density, { target: { value: '1' } })
    expect(density).toHaveAttribute('aria-valuetext', '紧凑')
    expect(document.querySelector('.app-shell')).toHaveAttribute('data-density', 'compact')
    expect(screen.queryByText('精简首页')).not.toBeInTheDocument()
    expect(document.querySelector('.app-shell')).not.toHaveAttribute('data-home')
    const saved = JSON.parse(localStorage.getItem('kemo-layout:kesepain')!)
    expect(saved.density).toBe('compact')
    expect(saved).not.toHaveProperty('compactHome')
    fireEvent.change(size, { target: { value: '1' } })
    await waitFor(() => expect(document.documentElement.dataset.fontSize).toBe('medium'))
  })

  it('命令搜索支持输入法、方向键、Esc 焦点恢复与能力市场', async () => {
    renderApp('/chat?user=kesepain&session=s1')
    const trigger = screen.getByTitle('搜索历史对话')
    trigger.focus()
    fireEvent.keyDown(document, { key: 'k', ctrlKey: true })
    const input = screen.getByRole('textbox', { name: '搜索快捷指令' })
    expect(input).toHaveFocus()
    fireEvent.change(input, { target: { value: '/store' } })
    fireEvent.keyDown(input, { key: 'Enter', isComposing: true })
    expect(input).toHaveFocus()
    fireEvent.keyDown(input, { key: 'ArrowDown' })
    const target = within(screen.getByRole('dialog', { name: '全局搜索与命令' })).getByRole('button', { name: /能力市场/ })
    expect(target).toHaveFocus()
    fireEvent.keyDown(target, { key: 'Escape' })
    expect(trigger).toHaveFocus()
  })

  it('快捷指令面板按分组展示卡片并提供斜杠指令参考', async () => {
    renderApp('/chat')
    await waitFor(() => expect(screen.getAllByText('kesepain').length).toBeGreaterThan(0))
    fireEvent.keyDown(document, { key: 'k', ctrlKey: true })
    const commandDialog = screen.getByRole('dialog', { name: '全局搜索与命令' })
    expect(within(commandDialog).getByRole('heading', { name: '对话操作' })).toBeInTheDocument()
    expect(within(commandDialog).getByRole('heading', { name: '查看指令' })).toBeInTheDocument()
    expect(within(commandDialog).getByRole('heading', { name: '侧边栏功能' })).toBeInTheDocument()
    expect(within(commandDialog).getByText('打开记忆管理')).toBeInTheDocument()
    expect(within(commandDialog).getByText('编辑用户资料')).toBeInTheDocument()
    expect(commandDialog.querySelector('kbd')).not.toBeInTheDocument()
    expect(within(commandDialog).queryByText(/Ctrl K 打开/)).not.toBeInTheDocument()

    fireEvent.click(within(commandDialog).getByRole('button', { name: /查看斜杠指令/ }))
    expect(within(commandDialog).getByText('/compress')).toBeInTheDocument()
    expect(within(commandDialog).getByText('/remember <内容>')).toBeInTheDocument()
    expect(within(commandDialog).getByRole('button', { name: '返回快捷指令' })).toBeInTheDocument()
  })

  it('快捷指令中的对话操作复用对话栏原有处理逻辑', async () => {
    let compressionCalled = false
    server.use(
      http.get('/api/users/kesepain/sessions/s1/history', () => HttpResponse.json(cardHistory({
        user: 'kesepain', source: 'web', session_id: 's1',
        messages: [{ role: 'user', content: '需要压缩的问题' }, { role: 'assistant', content: '需要压缩的回答' }],
        integrations: [], integration_traces: [],
      }))),
      http.post('/api/users/kesepain/sessions/s1/compress', () => {
        compressionCalled = true
        return HttpResponse.json({
          user: 'kesepain', source: 'web', session_id: 's1', requested: true,
          compressed: false, absorbed_cards: 0, summary_exists: true,
          context: { absorbed_cards: 0 },
          memory: { status: 'skipped', user: 'kesepain', source: 'web', session_id: 's1', integration_number: 1, candidates: 0, reason: 'already_processed', extraction: { status: 'skipped', candidate_count: 0 }, retry_pending: false },
        })
      }),
    )
    renderApp('/chat?user=kesepain&session=s1')
    await screen.findByText('需要压缩的回答')
    fireEvent.keyDown(document, { key: 'k', ctrlKey: true })
    const commandDialog = screen.getByRole('dialog', { name: '全局搜索与命令' })
    fireEvent.click(within(commandDialog).getByRole('button', { name: /手动进行一次上下文压缩/ }))

    await waitFor(() => expect(compressionCalled).toBe(true))
    expect(screen.queryByRole('dialog', { name: '全局搜索与命令' })).not.toBeInTheDocument()
  })

  it('全部删除跨渠道历史携带当前页面标识，失败保留绑定，成功清理只读缓存', async () => {
    let deleted = false
    const requests: URL[] = []
    const mixed = [
      { ...session('s1', '当前工作', 3), source: 'web', title_source: 'manual' },
      { ...session('shared', '桌宠只读历史', 2), source: 'message:nya_desk_pet', title_source: 'manual' },
    ]
    server.use(
      http.get('/api/users/kesepain/sessions', ({ request }) => {
        const source = new URL(request.url).searchParams.get('source')
        return HttpResponse.json({
          user: 'kesepain', source: source || 'web',
          sessions: deleted ? [] : source === 'all' ? mixed : mixed.slice(0, 1),
        })
      }),
      http.delete('/api/users/kesepain/sessions', ({ request }) => {
        requests.push(new URL(request.url))
        if (requests.length === 1) return HttpResponse.json({
          error: { code: 'conflict', message: '其他设备正在使用对话' },
        }, { status: 409 })
        deleted = true
        return HttpResponse.json({
          user: 'kesepain', source: 'all', deleted: true, deleted_sessions: 29, raw_preserved: false,
        })
      }),
    )
    const app = renderApp('/chat?user=kesepain&session=s1')
    app.client.setQueryData(['readonly-history', 'kesepain', 'message:nya_desk_pet', 'shared'], { stale: true })
    app.client.setQueryData(['readonly-history', 'reviewer', 'cli', 'other'], { keep: true })
    fireEvent.click(await screen.findByTitle('搜索历史对话'))
    const drawer = await screen.findByRole('dialog', { name: '历史对话' })
    expect(await within(drawer).findByText('桌宠只读历史')).toBeInTheDocument()
    fireEvent.click(within(drawer).getByRole('button', { name: '全部删除' }))
    fireEvent.click(screen.getByRole('button', { name: '确认全部删除' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('其他设备正在使用对话')
    expect(app.getSearch()).toContain('session=s1')
    expect(app.client.getQueryData(['readonly-history', 'kesepain', 'message:nya_desk_pet', 'shared'])).toEqual({ stale: true })
    fireEvent.click(screen.getByRole('button', { name: '确认全部删除' }))
    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
    await waitFor(() => expect(app.getSearch()).not.toContain('session=s1'))
    expect(requests).toHaveLength(2)
    expect(requests[0].searchParams.get('source')).toBe('all')
    expect(requests[0].searchParams.get('client_id')).toBeTruthy()
    expect(requests[1].searchParams.get('client_id')).toBe(requests[0].searchParams.get('client_id'))
    expect(app.client.getQueryData(['readonly-history', 'kesepain', 'message:nya_desk_pet', 'shared'])).toBeUndefined()
    expect(app.client.getQueryData(['readonly-history', 'reviewer', 'cli', 'other'])).toEqual({ keep: true })
  })

  it('顶部历史搜索保存当前对话后跳转到指定历史会话', async () => {
    let extractedSession = ''
    let closedSession = ''
    let reopenedSession = ''
    const sessions = [
      { ...session('s1', '当前工作', 3), title_source: 'manual', state: 'open' },
      { ...session('s2', '项目复盘', 8), title_source: 'manual', state: 'closed' },
    ]
    const requestedQueries: string[] = []
    server.use(
      http.get('/api/users/kesepain/sessions', ({ request }) => {
        const query = new URL(request.url).searchParams.get('query') || ''
        requestedQueries.push(query)
        return HttpResponse.json({
          user: 'kesepain',
          source: 'web',
          sessions: query ? sessions.filter((item) => item.title.includes(query)) : [sessions[0]],
        })
      }),
      http.post('/api/users/kesepain/sessions/:sessionId/extract-memory', ({ params }) => {
        extractedSession = String(params.sessionId)
        return HttpResponse.json({ status: 'completed', user: 'kesepain', source: 'web', session_id: params.sessionId, integration_number: 3, candidates: 0, extraction: { status: 'completed', candidate_count: 0 } })
      }),
      http.post('/api/users/kesepain/sessions/:sessionId/close', ({ params }) => {
        closedSession = String(params.sessionId)
        return HttpResponse.json({ user: 'kesepain', source: 'web', session_id: params.sessionId, closed: true, session: { ...sessions[0], state: 'closed' } })
      }),
      http.post('/api/users/kesepain/sessions/:sessionId/reopen', ({ params }) => {
        reopenedSession = String(params.sessionId)
        return HttpResponse.json({ user: 'kesepain', source: 'web', session_id: params.sessionId, reopened: true, session: { ...sessions[1], state: 'open' } })
      }),
      http.post('/api/users/kesepain/sessions/s2/lease', () => reopenedSession === 's2'
        ? HttpResponse.json({ leased: true })
        : HttpResponse.json({ error: { code: 'session_closed', message: 'closed' } }, { status: 404 })),
      http.get('/api/users/kesepain/sessions/s2/history', () => HttpResponse.json({
        ...cardHistory({ user: 'kesepain', source: 'web', session_id: 's2', messages: [], integrations: [], integration_traces: [] }),
        state: reopenedSession === 's2' ? 'open' : 'closed',
      })),
    )
    const { getSearch } = renderApp('/chat?user=kesepain&session=s1')
    fireEvent.click(await screen.findByTitle('搜索历史对话'))

    const historyDrawer = await screen.findByRole('dialog', { name: '历史对话' })
    const searchInput = within(historyDrawer).getByRole('textbox', { name: '搜索历史对话名称' })
    fireEvent.change(searchInput, { target: { value: '项目' } })
    fireEvent.click(within(historyDrawer).getByRole('button', { name: '搜索历史对话' }))
    fireEvent.click(await within(historyDrawer).findByRole('button', { name: '打开对话 项目复盘' }))
    expect(requestedQueries).toContain('项目')
    const switchDialog = screen.getByRole('alertdialog', { name: '确认切换历史对话？' })
    expect(switchDialog.parentElement?.parentElement).toBe(document.body)
    fireEvent.click(within(switchDialog).getByRole('button', { name: '确认切换' }))

    await waitFor(() => expect(closedSession).toBe('s1'))
    await waitFor(() => expect(getSearch()).toContain('session=s2'))
    const resume = await screen.findByRole('button', { name: '继续此对话' })
    expect(reopenedSession).toBe('')
    fireEvent.click(resume)
    await waitFor(() => expect(reopenedSession).toBe('s2'))
    await waitFor(() => expect(screen.queryByRole('button', { name: '继续此对话' })).not.toBeInTheDocument())
    expect(extractedSession).toBe('')
    expect(screen.queryByRole('dialog', { name: '历史对话' })).not.toBeInTheDocument()
  })

  it('历史抽屉选择日期后使用独立日期查询加载归档', async () => {
    // Calendar defaults to the Shanghai current month. Pin only Date so this
    // contract remains deterministic without replacing the async timer APIs
    // used by React Query and Testing Library.
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-09-25T04:00:00+00:00'))
    const requestedDates: string[] = []
    let reopenedSession = ''
    server.use(
      http.get('/api/users/kesepain/sessions', ({ request }) => {
        const selectedDate = new URL(request.url).searchParams.get('date') || ''
        requestedDates.push(selectedDate)
        return HttpResponse.json({
          user: 'kesepain',
          source: 'all',
          date: selectedDate,
          sessions: selectedDate === '2026-09-24'
            ? [{ ...session('dated-session', '日期归档', 2), title_source: 'manual', state: 'closed', updated_at: '2026-09-24T08:00:00+00:00' }]
            : [{ ...session('s1', '当前工作', 3), title_source: 'manual', state: 'open' }],
          has_more: false,
          next_cursor: '',
        })
      }),
      http.post('/api/users/kesepain/sessions/:sessionId/reopen', ({ params }) => {
        reopenedSession = String(params.sessionId)
        return HttpResponse.json({
          user: 'kesepain', source: 'web', session_id: params.sessionId, reopened: true,
          session: { ...session('dated-session', '日期归档', 2), title_source: 'manual', state: 'open' },
        })
      }),
      http.post('/api/users/kesepain/sessions/dated-session/lease', () =>
        HttpResponse.json({ error: { code: 'session_closed', message: 'closed' } }, { status: 404 })),
      http.get('/api/users/kesepain/sessions/dated-session/history', () => HttpResponse.json({
        ...cardHistory({ user: 'kesepain', source: 'web', session_id: 'dated-session', messages: [], integrations: [], integration_traces: [] }),
        state: 'closed',
      })),
    )
    const { getSearch } = renderApp('/chat?user=kesepain&session=s1')
    fireEvent.click(await screen.findByTitle('搜索历史对话'))

    const historyDrawer = await screen.findByRole('dialog', { name: '历史对话' })
    fireEvent.click(within(historyDrawer).getByRole('button', { name: '按日期筛选历史归档' }))
    const calendar = screen.getByRole('dialog', { name: '选择历史归档日期' })
    fireEvent.click(within(calendar).getByRole('button', { name: '2026年9月24日' }))

    await waitFor(() => expect(requestedDates).toContain('2026-09-24'))
    expect(await within(historyDrawer).findByText('日期归档')).toBeInTheDocument()
    expect(requestedDates).toContain('2026-09-24')
    expect(screen.getByRole('dialog', { name: '选择历史归档日期' })).toBe(calendar)
    fireEvent.click(within(calendar).getByRole('button', { name: '2026年9月23日' }))
    expect(await within(historyDrawer).findByText('当前工作')).toBeInTheDocument()
    expect(requestedDates).toContain('2026-09-23')
    fireEvent.click(within(calendar).getByRole('button', { name: '2026年9月24日' }))
    expect(await within(historyDrawer).findByText('日期归档')).toBeInTheDocument()
    expect(within(historyDrawer).queryByText('当前工作')).not.toBeInTheDocument()
    fireEvent.click(within(historyDrawer).getByRole('button', { name: '打开对话 日期归档' }))
    const switchDialog = screen.getByRole('alertdialog', { name: '确认切换历史对话？' })
    fireEvent.click(within(switchDialog).getByRole('button', { name: '确认切换' }))

    await waitFor(() => expect(getSearch()).toContain('session=dated-session'))
    expect(await screen.findByRole('button', { name: '继续此对话' })).toBeInTheDocument()
    expect(reopenedSession).toBe('')
  })

  it('输入框知识库按钮按真实目录展示文件并把引用写入草稿', async () => {
    renderApp('/chat?user=kesepain&session=s1')
    fireEvent.click(await screen.findByRole('button', { name: '打开知识库' }))

    const drawer = await screen.findByRole('dialog', { name: '知识库引用' })
    const tree = within(drawer).getByRole('tree', { name: '知识目录' })
    fireEvent.click(await within(tree).findByRole('treeitem', { name: '用户' }))
    expect(await within(tree).findByRole('treeitem', { name: 'notes.md' })).toBeInTheDocument()
    expect(within(drawer).queryByRole('button', { name: '全部' })).not.toBeInTheDocument()
    fireEvent.click(within(drawer).getByRole('button', { name: '引用 个人笔记' }))

    const composer = screen.getByRole('textbox', { name: '消息内容' }) as HTMLTextAreaElement
    await waitFor(() => expect(composer.value).toMatch(/^当前已指定知识库“个人笔记”/))
    expect(composer.value).toContain('"users/kesepain/knowledge/notes.md"')
    expect(composer.value).toContain('优先读取该文档内容')
    expect(composer.value).toContain('充分使用知识库提供的资料')
    expect(composer.value).not.toContain('\n')
    expect(screen.queryByRole('dialog', { name: '知识库引用' })).not.toBeInTheDocument()
    const prompt = composer.value

    fireEvent.click(screen.getByRole('button', { name: '打开知识库' }))
    const reopened = await screen.findByRole('dialog', { name: '知识库引用' })
    fireEvent.click(await within(reopened).findByRole('button', { name: '引用 个人笔记' }))
    expect(composer).toHaveValue(prompt)

    let submittedPrompt = ''
    server.use(http.post('/api/chat', async ({ request }) => {
      submittedPrompt = (await request.json() as { prompt: string }).prompt
      return new HttpResponse('event: done\ndata: {"type":"done","metadata":{"committed":true,"status":"completed"}}\n\n',
        { headers: { 'Content-Type': 'text/event-stream' } })
    }))
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(submittedPrompt).toBe(prompt))
  })

  it('聊天知识引用按真实路径搜索并写入原始文件路径标记', async () => {
    const documents = [
      { scope: 'user', relative_path: 'notes.md', title: '个人笔记', size: 120, updated_at: 1, active_for_main_agent: true },
      { scope: 'shared', relative_path: 'team.md', title: '共享规范', size: 90, updated_at: 1, active_for_main_agent: true },
      { scope: 'shared', relative_path: 'other.md', title: '其他资料', size: 90, updated_at: 1, active_for_main_agent: true },
    ]
    server.use(http.get('/api/users/kesepain/knowledge', () => HttpResponse.json({
      user: 'kesepain', documents, summary: { documents: 3, user_documents: 1, shared_documents: 2, global_documents: 0 },
      roots: ['user', 'shared', 'global'].map(scope => ({ scope, relative_path: scope === 'shared' ? 'knowledge/share' : `knowledge/${scope}`,
        absolute_path: `/project/knowledge/${scope}`, active_for_main_agent: true })), directories: [],
    })))
    renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' }) as HTMLTextAreaElement
    fireEvent.change(composer, { target: { value: '请参考规范' } })
    fireEvent.click(screen.getByRole('button', { name: '打开知识库' }))
    const drawer = await screen.findByRole('dialog', { name: '知识库引用' })
    await within(drawer).findByText('3 个可见知识文件')
    fireEvent.change(within(drawer).getByRole('textbox', { name: '搜索知识库' }), { target: { value: 'team.md' } })
    expect(await within(drawer).findByText('匹配 1 / 共 3 个知识文件')).toBeInTheDocument()
    const tree = within(drawer).getByRole('tree', { name: '知识目录' })
    expect(within(tree).queryByRole('treeitem', { name: 'notes.md' })).not.toBeInTheDocument()
    fireEvent.click(within(tree).getByRole('treeitem', { name: '共享' }))
    expect(await within(tree).findByRole('treeitem', { name: 'team.md' })).toBeInTheDocument()
    fireEvent.click(within(drawer).getByRole('button', { name: '引用 共享规范' }))
    await waitFor(() => expect(composer.value).toMatch(/^请参考规范\n当前已指定知识库“共享规范”/))
    expect(composer.value).toContain('"knowledge/share/team.md"')
    expect(screen.queryByRole('dialog', { name: '知识库引用' })).not.toBeInTheDocument()
  })

  it('聊天知识引用可将层级根路径追加到草稿', async () => {
    renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' }) as HTMLTextAreaElement
    fireEvent.click(screen.getByRole('button', { name: '打开知识库' }))
    const drawer = await screen.findByRole('dialog', { name: '知识库引用' })
    const tree = within(drawer).getByRole('tree', { name: '知识目录' })
    fireEvent.contextMenu(await within(tree).findByRole('treeitem', { name: '共享' }))
    fireEvent.click(screen.getByRole('menuitem', { name: '引用文件夹相对路径' }))
    await waitFor(() => expect(composer.value).toMatch(/^当前已指定知识库“共享”/))
    expect(composer.value).toContain('"knowledge/share"')
    expect(composer.value).toContain('优先读取目录内与任务相关的内容')
  })

  it('输入框能力按钮按类型追加简短引用并避免重复', async () => {
    server.use(http.get('/api/users/kesepain/store/package-references', () => HttpResponse.json({ packages: [] })))
    const references = vi.spyOn(globalThis, 'fetch')
    renderApp('/chat?user=kesepain&session=s1')
    const composer = await screen.findByRole('textbox', { name: '消息内容' }) as HTMLTextAreaElement
    fireEvent.change(composer, { target: { value: '先检查当前状态' } })
    fireEvent.click(screen.getByRole('button', { name: '打开能力引用' }))

    let drawer = await screen.findByRole('dialog', { name: '能力引用' })
    fireEvent.click(within(drawer).getByRole('tab', { name: '拓展' }))
    fireEvent.click(await within(drawer).findByRole('button', { name: '全局' }))
    expect(await within(drawer).findByText('智能灯光控制')).toBeInTheDocument()
    fireEvent.change(within(drawer).getByRole('textbox', { name: '搜索拓展' }), { target: { value: '客厅' } })
    fireEvent.click(within(drawer).getByRole('button', { name: '引用 智能灯光控制' }))

    await waitFor(() => expect(composer.value).toMatch(/^先检查当前状态\n当前已指定能力“智能灯光控制”/))
    expect(composer.value).toContain('"expand/global/example/expand_control.md"')
    expect(composer.value).toContain('拓展 global:example')
    const expandPrompt = composer.value
    expect(screen.queryByRole('dialog', { name: '能力引用' })).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '打开能力引用' }))
    drawer = await screen.findByRole('dialog', { name: '能力引用' })
    fireEvent.click(within(drawer).getByRole('tab', { name: '技能' }))
    fireEvent.click(within(drawer).getByRole('button', { name: '用户' }))
    fireEvent.click(await within(drawer).findByRole('button', { name: '引用 用户自建技能' }))
    await waitFor(() => expect(composer.value).toContain('\n当前已指定能力“用户自建技能”'))
    expect(composer.value.startsWith(expandPrompt)).toBe(true)
    expect(composer.value).toContain('"users/kesepain/user_skills/user_create/manual/SKILL.md"')

    fireEvent.click(screen.getByRole('button', { name: '打开能力引用' }))
    drawer = await screen.findByRole('dialog', { name: '能力引用' })
    fireEvent.click(within(drawer).getByRole('tab', { name: '插件' }))
    expect(within(drawer).getByRole('navigation', { name: '插件层级' })).toHaveTextContent('全局')
    fireEvent.click(await within(drawer).findByRole('button', { name: '引用 clock' }))
    await waitFor(() => expect(composer.value).toContain('\n当前已指定能力“clock”'))
    expect(composer.value).toContain('"plugins/clock/SKILL.md"')
    expect(composer.value).toContain('插件 clock')
    const prompt = composer.value

    fireEvent.click(screen.getByRole('button', { name: '打开能力引用' }))
    drawer = await screen.findByRole('dialog', { name: '能力引用' })
    fireEvent.click(within(drawer).getByRole('tab', { name: '拓展' }))
    fireEvent.click(await within(drawer).findByRole('button', { name: '全局' }))
    fireEvent.click(await within(drawer).findByRole('button', { name: '引用 智能灯光控制' }))
    expect(composer).toHaveValue(prompt)

    let submittedPrompt = ''
    server.use(http.post('/api/chat', async ({ request }) => {
      submittedPrompt = (await request.json() as { prompt: string }).prompt
      return new HttpResponse('event: done\ndata: {"type":"done","metadata":{"committed":true,"status":"completed"}}\n\n',
        { headers: { 'Content-Type': 'text/event-stream' } })
    }))
    fireEvent.click(screen.getByRole('button', { name: '发送' }))
    await waitFor(() => expect(submittedPrompt).toBe(prompt))
    const expandRequests = references.mock.calls
      .map(([input]) => new URL(input instanceof Request ? input.url : String(input), window.location.origin))
      .filter(url => url.pathname === '/api/users/kesepain/expand')
    expect(expandRequests).toHaveLength(1)
    expect(expandRequests[0].searchParams.get('include_files')).toBe('false')
    references.mockRestore()
  })

  it('最近对话扩展至八条，超出范围的当前会话仍保留入口', async () => {
    vi.stubGlobal('innerWidth', 1366)
    const sessions = Array.from({ length: 10 }, (_, i) => ({
      ...session('s' + (10 - i), '对话样例 ' + (10 - i), 10 - i), title_source: 'manual',
    }))
    server.use(http.get('/api/users/kesepain/sessions', () => HttpResponse.json({
      user: 'kesepain', source: 'web', sessions,
    })))
    renderApp('/chat?user=kesepain&session=s1')
    const nav = within(screen.getByLabelText('主导航'))
    expect(await nav.findByText('对话样例 1')).toBeVisible()
    expect(nav.getAllByText(/^对话样例 /)).toHaveLength(8)
    expect(nav.getByText('对话样例 10')).toBeVisible()
    expect(nav.queryByText('对话样例 2')).not.toBeInTheDocument()
  })

  it('输入框下方直接显示五组快捷键，不使用折叠菜单', async () => {
    renderApp('/chat?user=kesepain&session=s1')
    const hints = await screen.findByRole('group', { name: '快捷键' })
    expect(hints.closest('details')).toBeNull()
    expect(hints.querySelector('summary')).toBeNull()
    for (const label of ['发送', '换行', '本轮引导', '延迟引导', '命令面板']) {
      expect(within(hints).getByText(new RegExp(label))).toBeVisible()
    }
  })

  it('样例侧栏提供最近对话，完整历史仍由顶栏抽屉查看', async () => {
    vi.stubGlobal('innerWidth', 1366)
    server.use(http.get('/api/users/kesepain/sessions', () => HttpResponse.json({
      user: 'kesepain', source: 'web', sessions: [session('s1', '历史 1', 1)],
    })))
    renderApp('/chat?user=kesepain')

    await screen.findByTitle('搜索历史对话')
    expect(screen.getByText('最近对话')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /全部删除/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '历史 1' })).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '收缩侧边栏' }))
    const expandButton = screen.getByRole('button', { name: '展开侧边栏' })
    expect(expandButton.querySelector('.brand-mark img')).toHaveAttribute('src', '/api/logo')
    expect(screen.queryByRole('button', { name: '全局搜索与命令' })).not.toBeInTheDocument()
    expect(document.querySelector('.brand-mark img')).toHaveAttribute('alt', 'kemo-agent Logo')
    expect(document.querySelector('a[aria-label="身份与人格"]')).toHaveAttribute('title', '身份与人格')
    fireEvent.click(expandButton)
    expect(screen.getByRole('button', { name: '收缩侧边栏' })).toBeInTheDocument()
  })

  it('记忆总开关与用户分类和注入上限分开保存，刷新保留关闭总开关时的用户选择', async () => {
    let globalMemory = { prompt_injection: false, temporary_injection_limits: { seven_days: 100, one_month: 200, half_year: 300 } }
    let userMemory: Record<string, unknown> = { tiered_prompt_injection: false, important_prompt_injection: true, temporary_injection_limits: { seven_days: 7 } }
    const globalSaves: Record<string, unknown>[] = []
    const userSaves: Record<string, unknown>[] = []
    server.use(
      http.get('/api/global-config', () => HttpResponse.json({ scope: 'global', config: { memory: globalMemory }, redacted_paths: [] })),
      http.get('/api/users/kesepain/config/full', () => HttpResponse.json({ user: 'kesepain', config: { memory: userMemory }, redacted_paths: [] })),
      http.patch('/api/global-config', async ({ request }) => {
        const { changes } = await request.json() as { changes: { memory: { prompt_injection: boolean } } }
        globalMemory = { ...globalMemory, ...changes.memory }
        globalSaves.push(changes.memory)
        return HttpResponse.json({ scope: 'global', config: { memory: globalMemory }, redacted_paths: [], updated: true })
      }),
      http.patch('/api/users/kesepain/config', async ({ request }) => {
        const { changes } = await request.json() as { changes: { memory: Record<string, unknown> } }
        userMemory = changes.memory
        userSaves.push(userMemory)
        return HttpResponse.json({ user: 'kesepain', config: { memory: userMemory }, redacted_paths: [], updated: true })
      }),
    )
    const app = renderApp('/settings?user=kesepain&tab=memory')
    const master = await screen.findByRole('switch', { name: '自动注入记忆' })
    const temporary = screen.getByRole('switch', { name: '注入临时层级记忆' })
    const permanent = screen.getByRole('switch', { name: '注入永久层级记忆' })
    const important = screen.getByRole('switch', { name: '注入临时重要记忆' })
    expect(master).not.toBeChecked()
    expect(temporary).not.toBeChecked()
    expect(permanent).not.toBeChecked()
    expect(permanent).toBeDisabled()
    expect(important).toBeChecked()
    expect(temporary).toBeDisabled()
    expect(important).toBeDisabled()
    expect(screen.getByRole('spinbutton', { name: '周记忆上限' })).toBeDisabled()
    expect(screen.getByRole('group', { name: '热画像取材' }).querySelector('input')).toBeEnabled()
    expect(screen.getByText(/关闭后仍可通过工具检索/)).toBeInTheDocument()
    expect(screen.getByText(/普通变化按段标记失效；遗忘、暂停使用或来源异常时阻止注入。/)).toBeInTheDocument()
    expect(screen.getByRole('spinbutton', { name: '周记忆上限' })).toHaveValue(7)
    expect(screen.getByRole('spinbutton', { name: '月记忆上限' })).toHaveValue(200)
    expect(within(temporary.closest('.setting-row') as HTMLElement).getByText('用户')).toBeInTheDocument()
    expect(within(master.closest('.setting-row') as HTMLElement).getByText('全局')).toBeInTheDocument()

    fireEvent.click(master)
    expect(temporary).toBeEnabled()
    expect(important).toBeEnabled()
    expect(screen.getByRole('spinbutton', { name: '周记忆上限' })).toBeDisabled()
    fireEvent.click(permanent)
    expect(permanent).toBeChecked()
    expect(screen.getByRole('spinbutton', { name: '周记忆上限' })).toBeDisabled()
    fireEvent.click(temporary)
    expect(screen.getByRole('spinbutton', { name: '周记忆上限' })).toBeEnabled()
    fireEvent.click(important)
    for (const [name, value] of [['周记忆上限', '11'], ['月记忆上限', '22'], ['半年记忆上限', '33']]) {
      fireEvent.change(screen.getByRole('spinbutton', { name }), { target: { value } })
      expect(master).toBeChecked()
      expect(temporary).toBeChecked()
      expect(important).not.toBeChecked()
    }
    fireEvent.click(screen.getByRole('button', { name: '保存记忆与上下文' }))
    await waitFor(() => expect(globalSaves).toEqual([{ prompt_injection: true }]))
    await waitFor(() => expect(userSaves).toEqual([{
      temporary_prompt_injection: true, permanent_prompt_injection: true, important_prompt_injection: false,
      portrait_sources: ['seven_days', 'one_month', 'half_year', 'permanent'],
      temporary_injection_limits: { seven_days: 11, one_month: 22, half_year: 33 },
    }]))
    await waitFor(() => expect(screen.getByRole('button', { name: '保存记忆与上下文' })).not.toBeDisabled())

    fireEvent.click(important)
    fireEvent.click(permanent)
    fireEvent.click(master)
    expect(important).toBeDisabled()
    expect(important).toBeChecked()
    fireEvent.click(screen.getByRole('button', { name: '保存记忆与上下文' }))
    await waitFor(() => expect(globalSaves).toHaveLength(2))
    await waitFor(() => expect(userSaves).toHaveLength(2))
    expect(globalSaves[1]).toEqual({ prompt_injection: false })
    expect(userSaves[1]).toEqual({
      temporary_prompt_injection: true, permanent_prompt_injection: false, important_prompt_injection: true,
      portrait_sources: ['seven_days', 'one_month', 'half_year', 'permanent'],
      temporary_injection_limits: { seven_days: 11, one_month: 22, half_year: 33 },
    })
    await act(async () => { await app.client.resetQueries({ queryKey: ['global-config'] }); await app.client.resetQueries({ queryKey: ['user-config', 'kesepain'] }) })
    expect(await screen.findByRole('switch', { name: '自动注入记忆' })).not.toBeChecked()
    expect(screen.getByRole('switch', { name: '注入临时层级记忆' })).toBeChecked()
    expect(screen.getByRole('switch', { name: '注入永久层级记忆' })).not.toBeChecked()
    expect(screen.getByRole('switch', { name: '注入临时重要记忆' })).toBeChecked()
    expect(screen.getByRole('spinbutton', { name: '周记忆上限' })).toHaveValue(11)
  })

  it('记忆模式、密钥环境变量和插件权限均保存到当前用户且不会写回脱敏密钥', async () => {
    const userSaves: Record<string, unknown>[] = []
    const storedProvider = { type: 'kemo', model: 'test-model', base_url: 'http://127.0.0.1:8741', api_key: '***', stream: false, reasoning_effort: 'medium' }
    server.use(http.patch('/api/users/kesepain/config', async ({ request }) => {
      const { changes } = await request.json() as { changes: Record<string, unknown> }
      userSaves.push(changes)
      return HttpResponse.json({ user: 'kesepain', config: { ...changes, provider: { ...storedProvider, ...changes.provider as object } },
        updated: true, redacted_paths: ['provider.api_key'] })
    }))
    renderApp('/settings?user=kesepain&tab=memory')
    fireEvent.change(await screen.findByRole('combobox', { name: '记忆模式' }), { target: { value: 'work' } })
    fireEvent.click(screen.getByRole('button', { name: '保存记忆与上下文' }))
    await waitFor(() => expect(userSaves).toHaveLength(1))
    expect(userSaves[0]).toMatchObject({ memory: { profile: 'work' } })
    await waitFor(() => expect(screen.getByRole('button', { name: '保存记忆与上下文' })).not.toBeDisabled())
    fireEvent.click(screen.getByRole('button', { name: '权限边界' }))
    for (const name of ['写入', '删除', '外部访问']) fireEvent.click(await screen.findByRole('checkbox', { name: `插件权限 · ${name}` }))
    fireEvent.click(screen.getByRole('button', { name: '保存权限边界' }))
    await waitFor(() => expect(userSaves).toHaveLength(2))
    expect(userSaves[1]).toMatchObject({ plugins: { permissions: ['read'] } })
    await waitFor(() => expect(screen.getByRole('button', { name: '保存权限边界' })).toHaveAttribute('data-phase', 'saved'))
    expect(screen.getByRole('button', { name: '保存权限边界' })).not.toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '模型与 Provider' }))
    fireEvent.change(await screen.findByRole('combobox', { name: '密钥环境变量' }), { target: { value: 'OPENAI_API_KEY' } })
    fireEvent.click(screen.getByRole('button', { name: '保存模型与 Provider' }))
    await waitFor(() => expect(userSaves).toHaveLength(3))
    expect(userSaves[2]).toMatchObject({ provider: { api_key_env: 'OPENAI_API_KEY' } })
    expect(userSaves[2].provider).not.toHaveProperty('api_key')
  })

  it('配置回执立刻确认模型，目录挂起或失败不撤销保存，密钥草稿不进入共享缓存', async () => {
    const draftKey = 'fixture-draft-key'
    let releasePatch!: () => void
    let releaseCatalog!: () => void
    const patchPending = new Promise<void>(resolve => { releasePatch = resolve })
    const catalogPending = new Promise<void>(resolve => { releaseCatalog = resolve })
    let reads = 0
    let writtenKey: unknown
    server.use(
      http.get('/api/users/kesepain/provider/models', async () => {
        if (++reads === 1) return HttpResponse.json({ data: [] })
        await catalogPending
        return HttpResponse.json({ error: { message: '目录暂不可用' } }, { status: 502 })
      }),
      http.patch('/api/users/kesepain/config', async ({ request }) => {
        const { changes } = await request.json() as { changes: { provider: Record<string, unknown> } }
        writtenKey = changes.provider.api_key
        await patchPending
        return HttpResponse.json({ user: 'kesepain', updated: true, redacted_paths: ['provider.api_key'], config: {
          provider: { type: 'kemo', base_url: 'http://127.0.0.1:8741', ...changes.provider, model: 'confirmed-model', api_key: '***' },
        } })
      }),
    )
    const { client } = renderApp('/settings?user=kesepain&session=s1&tab=provider')
    const cacheData = () => JSON.stringify([
      client.getQueryCache().getAll().map(query => query.state.data),
      client.getMutationCache().getAll().map(mutation => mutation.state),
    ])
    try {
      await screen.findByText('Kemo API 已验证，但当前密钥没有可用的 LLM 模型')
      const model = screen.getByLabelText('模型')
      const key = screen.getByLabelText('API Key')
      fireEvent.change(model, { target: { value: 'draft-model' } })
      fireEvent.change(key, { target: { value: draftKey } })
      fireEvent.click(screen.getByRole('button', { name: '保存模型与 Provider' }))
      expect(screen.getByRole('button', { name: '保存中…' })).toBeDisabled()
      await waitFor(() => expect(writtenKey).toBe(draftKey))
      expect(screen.getByTitle('模型与思考档位')).toHaveTextContent('test-model')
      expect(cacheData()).not.toContain(draftKey)
      expect(reads).toBe(1)

      releasePatch()
      expect(await screen.findByText('模型与 Provider 已保存')).toBeVisible()
      await waitFor(() => expect(reads).toBe(2))
      expect(screen.getByText('正在获取模型列表…')).toBeVisible()
      expect(screen.getByTitle('模型与思考档位')).toHaveTextContent('confirmed-model')
      expect(model).toHaveValue('confirmed-model')
      expect(key).toHaveValue('***')
      expect(cacheData()).not.toContain(draftKey)
      releaseCatalog()
      expect(await screen.findByText('目录暂不可用')).toBeVisible()
      expect(screen.getByText('模型与 Provider 已保存')).toBeVisible()
      expect(screen.queryByText(/用户配置保存失败/)).not.toBeInTheDocument()
    } finally { releasePatch(); releaseCatalog() }
  })

  it('配置 PATCH 失败不改变生效模型，保留模型与密钥草稿', async () => {
    server.use(http.patch('/api/users/kesepain/config', () =>
      HttpResponse.json({ error: { message: '配置校验不通过' } }, { status: 400 })))
    renderApp('/settings?user=kesepain&session=s1&tab=provider')
    const model = await screen.findByLabelText('模型')
    const key = screen.getByLabelText('API Key')
    fireEvent.change(model, { target: { value: 'retry-model' } })
    fireEvent.change(key, { target: { value: 'retry-key-fixture' } })
    fireEvent.click(screen.getByRole('button', { name: '保存模型与 Provider' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('用户配置保存失败：配置校验不通过')
    expect(screen.getByTitle('模型与思考档位')).toHaveTextContent('test-model')
    expect(model).toHaveValue('retry-model')
    expect(key).toHaveValue('retry-key-fixture')
    expect(screen.queryByText('模型与 Provider 已保存')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '保存模型与 Provider' })).toHaveAttribute('data-phase', 'idle')
  })

  it('用户配置已确认而全局写失败时分开显示结果并保留失败侧草稿', async () => {
    let releaseGlobal!: () => void
    const globalPending = new Promise<void>(resolve => { releaseGlobal = resolve })
    server.use(
      http.patch('/api/users/kesepain/config', async ({ request }) => {
        const { changes } = await request.json() as { changes: Record<string, unknown> }
        return HttpResponse.json({ user: 'kesepain', updated: true, config: changes, redacted_paths: [] })
      }),
      http.patch('/api/global-config', async () => {
        await globalPending
        return HttpResponse.json({ error: { message: '全局写入失败' } }, { status: 503 })
      }),
    )
    const { client } = renderApp('/settings?user=kesepain&tab=memory')
    try {
      const week = await screen.findByRole('spinbutton', { name: '周记忆上限' })
      const limit = screen.getByRole('spinbutton', { name: 'Token 上限' })
      fireEvent.change(week, { target: { value: '47' } })
      fireEvent.change(limit, { target: { value: '701000' } })
      fireEvent.click(screen.getByRole('button', { name: '保存记忆与上下文' }))
      expect(await screen.findByText('用户配置已保存')).toBeVisible()
      expect(screen.getByRole('button', { name: '保存中…' })).toBeDisabled()
      releaseGlobal()
      expect(await screen.findByRole('alert')).toHaveTextContent('全局配置保存失败：全局写入失败')
      expect(screen.getByText('用户配置已保存')).toBeVisible()
      expect(screen.queryByText('记忆与上下文 已保存')).not.toBeInTheDocument()
      expect(screen.getByRole('button', { name: '保存记忆与上下文' })).toHaveAttribute('data-phase', 'idle')
      expect(client.getQueryData(['user-config', 'kesepain'])).toMatchObject({ config: { memory: { temporary_injection_limits: { seven_days: 47 } } } })
      expect(limit).toHaveValue(701000)
    } finally { releaseGlobal() }
  })

  it('高级配置从设置导航打开并只提交被修改的全局字段', async () => {
    const saves: Record<string, unknown>[] = []
    server.use(http.patch('/api/global-config', async ({ request }) => {
      const { changes } = await request.json() as { changes: Record<string, unknown> }
      saves.push(changes)
      return HttpResponse.json({ scope: 'global', config: {}, updated: true, redacted_paths: [] })
    }))
    renderApp('/settings?user=kesepain')
    fireEvent.click(await screen.findByRole('button', { name: '高级配置' }))
    fireEvent.change(await screen.findByRole('spinbutton', { name: '媒体资源存活时间（秒）' }), { target: { value: '180' } })
    fireEvent.click(screen.getByRole('button', { name: '保存高级配置' }))
    await waitFor(() => expect(saves).toEqual([{ media_assets: { ttl_seconds: 180 } }]))
  })

  it('运行限制展示并保存多层并发与反压配置', async () => {
    const captured: { globalChanges?: Record<string, unknown>; userChanges?: Record<string, unknown> } = {}
    server.use(
      http.patch('/api/users/kesepain/config', async ({ request }) => {
        const payload = await request.json() as { changes: Record<string, unknown> }
        captured.userChanges = payload.changes
        return HttpResponse.json({ user: 'kesepain', config: payload.changes, redacted_paths: [], updated: true })
      }),
      http.patch('/api/global-config', async ({ request }) => {
        const payload = await request.json() as { changes: Record<string, unknown> }
        captured.globalChanges = payload.changes
        return HttpResponse.json({ scope: 'global', config: payload.changes, redacted_paths: [], updated: true })
      }),
    )
    renderApp('/settings?user=kesepain&tab=runtime')

    expect(await screen.findByText('Provider 并发控制')).toBeInTheDocument()
    expect(screen.getByRole('spinbutton', { name: '最大并发请求数' })).toHaveValue(10)
    expect(screen.getByRole('spinbutton', { name: '单用户最大并发聊天' })).toHaveValue(3)
    expect(screen.getByRole('spinbutton', { name: '消息路由队列上限' })).toHaveValue(20)
    expect(screen.getByRole('spinbutton', { name: '子代理队列上限' })).toHaveValue(50)
    expect(screen.queryByRole('spinbutton', { name: '单轮最大工具调用数' })).not.toBeInTheDocument()
    expect(screen.getByRole('spinbutton', { name: '单个工具最大连续使用上限' })).toHaveValue(8)
    const toolRetries = screen.getByRole('spinbutton', { name: '工具参数异常重试次数' })
    expect(toolRetries).toHaveValue(2)
    expect(toolRetries).toHaveAttribute('max', '8')
    expect(screen.getByRole('spinbutton', { name: '定时任务历史保留天数' })).toHaveValue(7)
    expect(screen.getByRole('switch', { name: 'Cron 自动退避' })).toBeChecked()
    expect(screen.getByRole('slider', { name: '退避触发阈值' })).toHaveValue('0.2')
    const timedApproval = screen.getByRole('switch', { name: '审批超时后继续执行' })
    expect(timedApproval).not.toBeChecked()

    fireEvent.click(timedApproval)
    fireEvent.change(screen.getByRole('spinbutton', { name: '最大并发请求数' }), { target: { value: '12' } })
    fireEvent.change(screen.getByRole('spinbutton', { name: 'Web 排队槽位上限' }), { target: { value: '7' } })
    fireEvent.change(screen.getByRole('spinbutton', { name: '单个工具最大连续使用上限' }), { target: { value: '9' } })
    fireEvent.change(toolRetries, { target: { value: '8' } })
    fireEvent.change(screen.getByRole('spinbutton', { name: '定时任务历史保留天数' }), { target: { value: '14' } })
    fireEvent.click(screen.getByRole('button', { name: '保存运行限制' }))
    await waitFor(() => expect(captured.globalChanges).toBeDefined())

    const providerRuntime = captured.globalChanges?.provider_runtime as Record<string, unknown>
    const web = captured.globalChanges?.web as Record<string, unknown>
    const tools = captured.globalChanges?.tools as Record<string, unknown>
    expect(tools).not.toHaveProperty('max_iterations')
    expect(providerRuntime.max_concurrent_requests).toBe(12)
    expect(web.max_pending_chats).toBe(7)
    expect(tools.consecutive_identical_call_limit).toBe(9)
    expect(tools.invalid_tool_arguments_retries).toBe(8)
    const cron = captured.globalChanges?.cron as Record<string, unknown>
    expect(cron.history_retention_days).toBe(14)
    expect(captured.userChanges?.task_plan).toMatchObject({ auto_accept: false, auto_accept_on_timeout: true })
    expect(captured.globalChanges?.task_plan).not.toHaveProperty('auto_accept_on_timeout')
  })

  it('拓展与感知仅配置注入闸门，不暴露旧的实时注入选项', async () => {
    let savedChanges: Record<string, unknown> | undefined
    server.use(
      http.patch('/api/users/kesepain/config', async ({ request }) => {
        const payload = await request.json() as { changes: Record<string, unknown> }
        savedChanges = payload.changes
        return HttpResponse.json({ user: 'kesepain', config: payload.changes, redacted_paths: [], updated: true })
      }),
    )
    renderApp('/settings?user=kesepain&tab=permissions')

    const expandMaster = await screen.findByRole('switch', { name: '拓展数据注入' })
    const perceptionMaster = screen.getByRole('switch', { name: '感知数据注入' })
    expect(expandMaster).toBeChecked()
    expect(perceptionMaster).toBeChecked()
    expect(screen.queryByText('插件权限级别')).not.toBeInTheDocument()
    expect(screen.queryByRole('switch', { name: '拓展数据实时注入' })).not.toBeInTheDocument()
    expect(screen.queryByRole('switch', { name: '感知数据实时注入' })).not.toBeInTheDocument()
    fireEvent.click(expandMaster)
    fireEvent.click(perceptionMaster)
    fireEvent.click(screen.getByRole('button', { name: '保存权限边界' }))
    await waitFor(() => expect(savedChanges).toBeDefined())

    const expand = savedChanges?.expand as Record<string, unknown>
    expect(expand.prompt_injection).toBe(false)
    expect(expand.global_whitelist).toEqual([])
    expect(expand.shared_whitelist).toEqual([])
    const perception = savedChanges?.perception as Record<string, unknown>
    expect(perception.prompt_injection).toBe(false)
    expect(perception.global_whitelist).toEqual([])
    expect(expand).not.toHaveProperty('realtime_injection')
    expect(perception).not.toHaveProperty('realtime_injection')
  })
})
