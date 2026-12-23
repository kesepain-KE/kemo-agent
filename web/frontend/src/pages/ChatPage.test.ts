import { cardHistory } from '../test/cardHistory'
import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { http, HttpResponse } from 'msw'
import { createElement as h } from 'react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { AppShell } from '../components/AppShell'
import { server } from '../test/server'
import { ChatPage, archiveTerminalPlansInConversation, buildHistoryItems, buildScheduledTaskItems, buildSenseDataItems, buildUserMessageMarkers, createDeltaEventBatcher, executeStopRequest, extractPlanSummary, finalizeCurrentRoundItems, formatSenseUpdateInterval, groupConversationItems, isFailedRunCompletion, isNearScrollBottom, isRetryAttemptProgress, isSuccessfulRunCompletion, mediaArtifactUrl, mergeHistoryPages, partitionAssistantTurnItems, prepareRunUserMessage, reduceRunEvent, removeSubmittedUploads, resetCurrentRoundItemsForRetry, resolveHistoryUserMessages, selectDockedPlan } from './ChatPage'
import type { ChatItem, CronTaskSummary, HistoryResponse, MediaArtifact, PlanSummary, RunEvent, SenseSourceSummary } from '../types/api'
import { shouldPlayCompletionSound } from './chatRunSupport'
import { resetProviderResponseForRetry } from './chatState'
import { splitInlineWidgets } from '../components/Chat/inlineWidgetProtocol'
import { mergeHistoryAndLiveItems, shouldPrefetchEarlierHistory } from './chatHistory'
import { chatDraftKey, useChatDraftStore } from '../store/chatDrafts'
import { packageReferenceDraft } from '../components/capabilityReferences'

it('拒收含凭据的消息时恢复内存草稿，不误报断流', async () => {
  const draft = '这是被拒收的测试消息'
  const key = chatDraftKey('kesepain', 's1')
  useChatDraftStore.getState().setMessage(key, draft, [])
  server.use(http.post('/api/chat', () => HttpResponse.json({
    error: { code: 'credential_in_chat', message: '请移除凭据后重试' },
  }, { status: 400 })))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = render(h(QueryClientProvider, { client },
    h(MemoryRouter, { initialEntries: ['/chat?user=kesepain&session=s1'] },
      h(Routes, null, h(Route, { path: '/', element: h(AppShell) },
        h(Route, { path: 'chat', element: h(ChatPage) }))),
    ),
  ))
  try {
    const input = await screen.findByRole('textbox', { name: '消息内容' })
    await waitFor(() => expect(input).toBeEnabled())
    fireEvent.keyDown(input, { key: 'Enter' })
    await screen.findByText('请移除凭据后重试')
    await waitFor(() => expect(input).toHaveValue(draft))
    expect(screen.queryByText(/响应连接已中断/)).toBeNull()
    expect(screen.queryByText(draft, { selector: ':not(textarea)' })).toBeNull()
  } finally {
    view.unmount()
    client.clear()
    useChatDraftStore.getState().clearDraft(key)
  }
})

it('过期能力包引用保留正文、附件和旧修订，用户重选后才提交新修订', async () => {
  const base = { binding_id: 'notes-user', binding_scope: 'user' as const, version: '1.0.0',
    binding_revision: 1, status: 'ready', referenceable: true, component_count: 1 }
  const latest = { ...base, version: '1.1.0', binding_revision: 2 }
  const pkg = { source_id: 'local', package_id: 'notes', name: '调研笔记包',
    default_binding_id: latest.binding_id, candidates: [latest] as [typeof latest] }
  const old = packageReferenceDraft(pkg, base, 'original-reference')
  const draft = `整理草稿\n${old.line}`
  const upload = { path: 'notes.txt', name: 'notes.txt', size: 6 }
  const key = chatDraftKey('kesepain', 's1')
  useChatDraftStore.getState().setMessage(key, draft, [old])
  useChatDraftStore.getState().setPendingUploads(key, [upload])
  const requests: Record<string, unknown>[] = []
  server.use(
    http.get('/api/users/kesepain/store/package-references', () => HttpResponse.json({ packages: [pkg] })),
    http.post('/api/chat', async ({ request }) => {
      requests.push(await request.json() as Record<string, unknown>)
      if (requests.length === 1) return HttpResponse.json({
        error: { code: 'reference_version_conflict', message: '安装绑定已更新，请重新选择后发送' },
      }, { status: 409 })
      return new HttpResponse('event: done\ndata: {"type":"done","metadata":{"status":"completed","committed":true}}\n\n',
        { headers: { 'Content-Type': 'text/event-stream' } })
    }),
  )
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = render(h(QueryClientProvider, { client },
    h(MemoryRouter, { initialEntries: ['/chat?user=kesepain&session=s1'] },
      h(Routes, null, h(Route, { path: '/', element: h(AppShell) },
        h(Route, { path: 'chat', element: h(ChatPage) }))),
    ),
  ))
  try {
    const input = await screen.findByRole('textbox', { name: '消息内容' })
    await waitFor(() => expect(input).toBeEnabled())
    fireEvent.keyDown(input, { key: 'Enter' })
    await screen.findByText('安装绑定已更新，请重新选择后发送')
    await waitFor(() => expect(input).toHaveValue(draft))
    expect(useChatDraftStore.getState().drafts[key]).toMatchObject({
      text: draft, pendingUploads: [upload], packageReferences: [old],
    })
    expect(requests).toHaveLength(1)
    expect(requests[0]).toMatchObject({ prompt: draft, uploaded_files: ['notes.txt'], capability_references: [old.intent] })
    fireEvent.click(screen.getByRole('button', { name: /引用能力|能力引用/ }))
    fireEvent.click(await screen.findByRole('button', { name: '引用 调研笔记包' }))
    expect(input).toHaveValue(`整理草稿\n${packageReferenceDraft(pkg, latest, 'unused').line}`)
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(requests[1]).toMatchObject({
      uploaded_files: ['notes.txt'],
      capability_references: [{ binding_id: base.binding_id, expected_binding_revision: 2 }],
    }))
  } finally {
    view.unmount()
    client.clear()
    useChatDraftStore.getState().clearDraft(key)
  }
})

it('从历史回读原绑定修订，不凭相同引用文本生成绑定', () => {
  const content = '请整理\n[能力包引用 local:notes] 原始说明'
  const snapshot = { binding_id: 'old-binding', binding_revision: 3, source_id: 'local',
    package_id: 'notes', version: '1.0.0', client_reference_id: 'old-reference' }
  const messages = buildHistoryItems(cardHistory({ messages: [
    { role: 'user', content, integration_number: 1 },
    { role: 'user', content, capability_references: [snapshot], integration_number: 2 },
  ] })).filter(item => item.kind === 'message')
  expect(messages[0]).not.toHaveProperty('packageReferences')
  expect(messages[1]).toMatchObject({ packageReferences: [{ key: 'local:notes', intent: {
    binding_id: 'old-binding', expected_binding_revision: 3, client_reference_id: 'old-reference',
  } }] })
})

it('ChatPage 把 Alt 和 Ctrl 引导原样发到当前运行，入队不等于已应用', async () => {
  let stream: ReadableStreamDefaultController<Uint8Array> | undefined
  let runId: string | undefined
  const guidance: Record<string, unknown>[] = []
  const choices: Record<string, unknown>[] = []
  server.use(
    http.post('/api/chat', () => new HttpResponse(new ReadableStream<Uint8Array>({
      start(controller) { stream = controller },
    }), { headers: { 'Content-Type': 'text/event-stream' } })),
    http.post('/api/runs/:runId/guidance', async ({ params, request }) => {
      runId = String(params.runId)
      const body = await request.json() as Record<string, unknown>
      guidance.push(body)
      return HttpResponse.json({ run_id: params.runId, status: 'accepted_current_run', queued: 1 })
    }),
    http.post('/api/runs/:runId/guidance/handoff', async ({ params, request }) => {
      choices.push({ ...await request.json() as Record<string, unknown>, runId: params.runId })
      return HttpResponse.json({ ok: true })
    }),
  )
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = render(h(QueryClientProvider, { client },
    h(MemoryRouter, { initialEntries: ['/chat?user=kesepain&session=s1'] },
      h(Routes, null, h(Route, { path: '/', element: h(AppShell) },
        h(Route, { path: 'chat', element: h(ChatPage) }))),
    ),
  ))
  try {
    const input = await screen.findByRole('textbox', { name: '消息内容' })
    await waitFor(() => expect(input).toBeEnabled())
    fireEvent.change(input, { target: { value: '开始任务' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(stream).toBeDefined())

    fireEvent.change(input, { target: { value: '等工具完成后处理' } })
    fireEvent.keyDown(input, { key: 'Enter', altKey: true })
    expect(await screen.findByText('已排队，等当前工具完成后引导')).toBeInTheDocument()
    expect(screen.queryByText('引导成功')).not.toBeInTheDocument()

    fireEvent.change(input, { target: { value: '立即检查设置' } })
    fireEvent.keyDown(input, { key: 'Enter', ctrlKey: true })
    await waitFor(() => expect(guidance).toMatchObject([
      { session_id: 's1', guidance: '等工具完成后处理', mode: 'background' },
      { session_id: 's1', guidance: '立即检查设置', mode: 'interrupt' },
    ]))

    const jobId = `job_${'a'.repeat(32)}`
    const guidanceId = guidance[1].guidance_id
    const failure = '后台作业名额已满，此调用仍在前台运行。'
    const emit = (event: RunEvent) => stream!.enqueue(new TextEncoder().encode(
      `event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`,
    ))
    emit({ type: 'tool_call_start', tool_name: 'wait_for_condition', tool_call_id: 'c1', metadata: { execution_id: 'exec_1' } })
    emit({ type: 'tool_call_start', tool_name: 'shell', tool_call_id: 'c2', metadata: { execution_id: 'exec_2' } })
    emit({ type: 'tool_call_result', tool_name: 'wait_for_condition', tool_call_id: 'c1', result: { ok: true, job_id: jobId },
      metadata: { status: 'handed_off', execution_id: 'exec_1', execution_live: false } })
    emit({ type: 'guidance_handoff', tool_name: 'wait_for_condition', tool_call_id: 'c1', content: '已转后台',
      metadata: { guidance_id: guidanceId, execution_id: 'exec_1', run_id: runId, status: 'handed_off', job_id: jobId } })
    const pending = { guidance_id: guidanceId, execution_id: 'exec_2', run_id: runId,
      status: 'awaiting_confirmation', reason: 'quota_full', actions: ['stop', 'wait'] }
    const tool = await screen.findByRole('button', { name: /shell/ })
    fireEvent.click(tool)
    emit({ type: 'guidance_handoff', tool_name: 'shell', tool_call_id: 'c2', content: failure, metadata: pending })
    emit({ type: 'guidance_handoff', tool_name: 'orphan', content: '无对应卡片',
      metadata: { ...pending, execution_id: 'missing' } })
    const bubble = (await screen.findByText(failure)).closest('.guidance-handoff-notice')!
    expect(bubble).toBeVisible()
    expect(bubble.previousElementSibling).toBe(tool.closest('.tool-call'))
    expect(tool).toHaveAttribute('aria-expanded', 'true')
    expect(screen.queryByText('无对应卡片')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '转后台并继续引导' })).not.toBeInTheDocument()
    const wait = screen.getByRole('button', { name: '继续等待' })
    fireEvent.click(wait)
    fireEvent.click(wait)
    await waitFor(() => expect(choices).toEqual([{
      user: 'kesepain', source: 'web', session_id: 's1', runId,
      guidance_id: guidanceId, execution_id: 'exec_2', action: 'wait',
    }]))
    expect(wait).toBeDisabled()
    const card = await screen.findByLabelText('已转后台')
    expect(card).toHaveClass('handed_off')
    expect(card.closest('.tool-call')).not.toHaveTextContent('已完成')
    expect(screen.getByRole('button', { name: jobId }).closest('.tool-call')).toBe(card.closest('.tool-call'))
    expect(screen.getByRole('button', { name: '停止生成' })).toBeInTheDocument()
    expect(screen.queryByText('引导成功')).not.toBeInTheDocument()
    emit({ type: 'tool_call_result', tool_name: 'shell', tool_call_id: 'c2', result: { ok: true },
      metadata: { execution_id: 'exec_2', execution_live: false, status: 'completed' } })
    emit({ type: 'text_delta', content: '继续推理中' })
    expect(await screen.findByText('继续推理中')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '继续等待' })).not.toBeInTheDocument()
  } finally {
    stream?.enqueue(new TextEncoder().encode('event: done\ndata: {"type":"done","metadata":{"status":"completed"}}\n\n'))
    stream?.close()
    view.unmount()
    client.clear()
  }
})

it('历史移交回执保留已转后台状态，不投影成完成或失败', () => {
  const jobId = `job_${'a'.repeat(32)}`
  const items = buildHistoryItems(cardHistory({
    messages: [{ role: 'user', content: '运行任务' }, { role: 'assistant', content: '已转后台' }],
    integration_traces: [{ integration_number: 1, tools: [{ call_id: 'c1', name: 'shell', status: 'handed_off',
      result_text: JSON.stringify({ ok: true, status: 'handed_off', job_id: jobId }) }] }],
  }))
  expect(items.find((item) => item.kind === 'tool')).toMatchObject({
    status: 'handed_off', resultText: expect.stringContaining(jobId),
  })
})

describe('正文内联组件消息链路', () => {
  const incompleteWidget = '分析如下：\n\n```kemo-widget\n{"schema_version":1,"id":"retry-widget"'

  it('历史恢复原样保留组件声明，由正文渲染层重新解析', () => {
    const widget = '```kemo-widget\n{"schema_version":1,"id":"history-widget","component":"metric-grid","props":{"items":[{"label":"通过","value":12}]}}\n```'
    const items = buildHistoryItems(cardHistory({
      user: 'alice', source: 'web', session_id: 's1',
      messages: [{ role: 'user', content: '查看摘要' }, { role: 'assistant', content: widget }],
      integrations: [], integration_traces: [],
    }))

    expect(items.find((item) => item.kind === 'message' && item.role === 'assistant')).toMatchObject({ content: widget })
    expect(splitInlineWidgets(widget)).toEqual(expect.arrayContaining([expect.objectContaining({ type: 'widget', complete: true })]))
  })

  it('重试快照不会把未闭合组件与下一次尝试拼接', () => {
    const retried = resetCurrentRoundItemsForRetry([
      { id: 'u1', kind: 'message', role: 'user', content: '生成组件' },
      { id: 'a1', kind: 'message', role: 'assistant', content: incompleteWidget, streaming: true },
    ], 1, 2)
    const snapshot = retried.find((item) => item.kind === 'message' && item.role === 'assistant')

    expect(snapshot).toMatchObject({ content: incompleteWidget, streaming: false })
    if (!snapshot || snapshot.kind !== 'message') throw new Error('retry snapshot missing')
    expect(splitInlineWidgets(snapshot.content)).toEqual(expect.arrayContaining([expect.objectContaining({ type: 'widget', complete: false })]))
    expect(retried).toEqual(expect.arrayContaining([expect.objectContaining({ kind: 'retry_boundary', phase: 'active', attempt: 2 })]))
  })

  it('编辑重发后从聊天历史中排除整轮已撤回的原始卡片', () => {
    const history = cardHistory({
      user: 'alice', source: 'web', session_id: 's1',
      messages: [
        { role: 'user', content: '保留的问题' },
        { role: 'assistant', content: '保留的回答' },
        { role: 'user', content: '已编辑的问题' },
        { role: 'assistant', content: '旧回答' },
      ],
      integrations: [
        { integration_id: 'i_1', integration_number: 1 },
        { integration_id: 'i_2', integration_number: 2, withdrawn: true },
      ],
    })
    const messages = buildHistoryItems(history).filter((item) => item.kind === 'message')

    expect(messages).toEqual([
      expect.objectContaining({ role: 'user', content: '保留的问题' }),
      expect.objectContaining({ role: 'assistant', content: '保留的回答' }),
    ])
  })
})

describe('历史轮次预加载', () => {
  it('视口进入已加载最早轮次前两轮时自动预取更早历史', () => {
    expect(shouldPrefetchEarlierHistory(18, 20, true)).toBe(true)
    expect(shouldPrefetchEarlierHistory(17, 20, true)).toBe(true)
    expect(shouldPrefetchEarlierHistory(23, 20, true)).toBe(false)
    expect(shouldPrefetchEarlierHistory(20, 20, false)).toBe(false)
  })
})

describe('reduceRunEvent', () => {
  it('思考插入正文后继续原气泡，正常收尾不重复插入正文', () => {
    const ids = { response_id: 'resp_one', item_id: 'msg_body' }
    const tail = '源码。我先查清楚 worker 是什么。'
    const content = `回到${tail}`
    let items = reduceRunEvent([], { type: 'text_delta', ...ids, content: '回到' })
    const id = items[0].id
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '确认入口。' })
    expect(items[0]).toMatchObject({ streaming: false })

    items = reduceRunEvent(items, { type: 'text_delta', ...ids, content: tail })
    expect(partitionAssistantTurnItems(items).assistantMessages).toMatchObject([
      { id, content, streaming: true },
    ])

    items = reduceRunEvent(items, { type: 'done', metadata: {
      status: 'completed', text: content, final_item_ids: [ids.item_id],
    } })
    expect(partitionAssistantTurnItems(items).assistantMessages).toMatchObject([
      { id, content, level: 'final', streaming: false },
    ])
  })

  it('工具调用前后的正文即使复用同一 Item ID 也保持两张气泡', () => {
    const ids = { response_id: 'resp_one', item_id: 'msg_body' }
    let items = reduceRunEvent([], { type: 'text_delta', ...ids, content: '调用前' })
    items = reduceRunEvent(items, { type: 'tool_call_start', tool_call_id: 'c1', tool_name: 'file' })
    items = reduceRunEvent(items, { type: 'tool_call_result', tool_call_id: 'c1', result: { ok: true } })
    items = reduceRunEvent(items, { type: 'text_delta', ...ids, content: '调用后' })

    expect(items).toMatchObject([
      { kind: 'message', role: 'assistant', content: '调用前', streaming: false },
      { kind: 'tool', callId: 'c1', status: 'success' },
      { kind: 'message', role: 'assistant', content: '调用后', streaming: true },
    ])
  })

  it.each([{ response_id: 'resp_one' }, { response_id: 'resp_one', item_id: '' }])(
    'Item ID 缺失或为空时不续写被思考收束的正文：%j', (ids) => {
      let items = reduceRunEvent([], { type: 'text_delta', ...ids, content: '前段' })
      items = reduceRunEvent(items, { type: 'reasoning_delta', content: '继续分析。' })
      items = reduceRunEvent(items, { type: 'text_delta', ...ids, content: '后段' })

      expect(partitionAssistantTurnItems(items).assistantMessages).toMatchObject([
        { content: '前段', streaming: false }, { content: '后段', streaming: true },
      ])
    },
  )

  it.each(['resp_second', undefined])('响应 ID 不匹配时不续写被思考收束的正文：%s', (response_id) => {
    let items = reduceRunEvent([], {
      type: 'text_delta', response_id: 'resp_one', item_id: 'msg_body', content: '上一响应',
    })
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '继续分析。' })
    items = reduceRunEvent(items, { type: 'text_delta', response_id, item_id: 'msg_body', content: '新正文' })

    expect(partitionAssistantTurnItems(items).assistantMessages).toMatchObject([
      { content: '上一响应', streaming: false }, { content: '新正文', streaming: true },
    ])
  })

  it('同一响应交错输出不同正文时只让正在续写的气泡处于流式状态', () => {
    const ids = { response_id: 'resp_one', item_id: 'msg_body' }
    let items = reduceRunEvent([], { type: 'text_delta', ...ids, content: '甲' })
    items = reduceRunEvent(items, { type: 'text_delta', response_id: 'resp_one', item_id: 'msg_other', content: '乙' })
    items = reduceRunEvent(items, { type: 'text_delta', ...ids, content: '的续写' })

    expect(partitionAssistantTurnItems(items).assistantMessages).toMatchObject([
      { content: '甲的续写', streaming: true }, { content: '乙', streaming: false },
    ])
  })

  it('同一响应中的 commentary 和 final 消息分别收集，只把后端确认的最终正文放到正文区', () => {
    let items = reduceRunEvent([], {
      type: 'text_delta', response_id: 'resp_one', item_id: 'msg_commentary', content: '正在核对',
    })
    items = reduceRunEvent(items, {
      type: 'text_delta', response_id: 'resp_one', item_id: 'msg_final', content: '最终结果',
    })
    items = reduceRunEvent(items, { type: 'done', metadata: {
      status: 'completed', text: '最终结果', final_item_ids: ['msg_final'],
    } })
    expect(items.filter((item) => item.kind === 'message')).toEqual([
      expect.objectContaining({ content: '正在核对', level: 'interim', streaming: false }),
      expect.objectContaining({ content: '最终结果', level: 'final', streaming: false }),
    ])
  })

  it('不同响应复用 Item ID 也不会把两次正文拼接', () => {
    let items = reduceRunEvent([], {
      type: 'text_delta', response_id: 'resp_first', item_id: 'msg_body', content: '阶段性说明',
    })
    items = reduceRunEvent(items, {
      type: 'text_delta', response_id: 'resp_second', item_id: 'msg_body', content: '最终结果',
    })
    items = reduceRunEvent(items, { type: 'done', metadata: {
      status: 'completed', text: '最终结果', final_item_ids: ['msg_body'],
    } })
    expect(items.filter((item) => item.kind === 'message')).toHaveLength(2)
    expect(items.at(-1)).toMatchObject({ content: '最终结果', level: 'final' })
  })

  it.each(['partial', 'failed', 'cancelled', 'limited'])('%s 收尾不把阶段性正文标成最终正文', (status) => {
    const items: ChatItem[] = [
      { id: 'u1', kind: 'message', role: 'user', content: '执行任务' },
      { id: 'a1', kind: 'message', role: 'assistant', content: '开始执行', streaming: true },
      { id: 't1', kind: 'tool', callId: 'tool_one', name: 'shell', status: 'running' },
    ]
    const result = reduceRunEvent(items, { type: 'done', metadata: {
      status, unfinished_tasks: [{ tool_call_id: 'tool_one', execution_live: true }],
    } })
    expect(result.some((item) => item.kind === 'message' && item.level === 'final')).toBe(false)
    expect(result.find((item) => item.kind === 'tool')).toMatchObject({ status: 'still_running' })
  })

  it('正常完成时从终态补齐未通过正文增量发送的拒绝答复，不把旧正文当成最终交付', () => {
    const items: ChatItem[] = [
      { id: 'u1', kind: 'message', role: 'user', content: '执行任务' },
      { id: 'a1', kind: 'message', role: 'assistant', content: '正在检查', providerItemId: 'msg_old' },
    ]
    const result = reduceRunEvent(items, { type: 'done', metadata: {
      status: 'completed', text: '无法执行该操作', final_item_ids: ['msg_refusal'],
    } })
    expect(result[1]).toMatchObject({ content: '正在检查', level: 'interim' })
    expect(result.at(-1)).toMatchObject({ content: '无法执行该操作', level: 'final', streaming: false })
  })

  it('重试成功收到下一次尝试的首个事件后清除重试气泡', () => {
    expect(isRetryAttemptProgress({ type: 'reasoning_delta', content: '新尝试' })).toBe(true)
    expect(isRetryAttemptProgress({ type: 'tool_call_start', tool_name: 'file' })).toBe(true)
    expect(isRetryAttemptProgress({ type: 'retrying', content: '等待重试' })).toBe(false)
    expect(isRetryAttemptProgress({ type: 'error', metadata: { retryable: true, committed: false } })).toBe(false)
  })

  it('在下一帧合并增量，工具边界或页面隐藏立即冲刷', () => {
    vi.useFakeTimers({ toFake: ['requestAnimationFrame', 'cancelAnimationFrame'] })
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
    const batches: RunEvent[][] = []
    const batcher = createDeltaEventBatcher((events) => batches.push(events))
    try {
      for (let index = 0; index < 100; index += 1) {
        batcher.push({ type: 'text_delta', content: String(index) })
      }
      expect(batches).toHaveLength(0)
      vi.advanceTimersToNextFrame()
      expect(batches).toHaveLength(1)
      expect(batches[0].map(event => event.content)).toEqual(Array.from({ length: 100 }, (_, i) => String(i)))

      batcher.push({ type: 'reasoning_delta', content: '等待工具前冲刷' })
      batcher.flush()
      expect(batches).toHaveLength(2)
      expect(batches[1][0].type).toBe('reasoning_delta')

      batcher.push({ type: 'text_delta', content: '隐藏前收到' })
      hidden.mockReturnValue(true)
      document.dispatchEvent(new Event('visibilitychange'))
      batcher.push({ type: 'text_delta', content: '隐藏期间收到' })
      expect(batches.flat().slice(-2).map(event => event.content)).toEqual(['隐藏前收到', '隐藏期间收到'])
      vi.advanceTimersToNextFrame()
      expect(batches).toHaveLength(4)
    } finally {
      batcher.dispose()
      hidden.mockRestore()
      vi.useRealTimers()
    }
  })

  it('上下文压缩事件更新运行中的压缩状态记录', () => {
    let items = reduceRunEvent([], {
      type: 'context_compression',
      content: '正在压缩对话上下文',
      metadata: {
        status: 'started', run_id: 'run-1', trigger: 'occupancy',
        history_tokens_before: 80, absorbed_cards: 60, history_tokens_after: 20,
        memory_mode: 'background',
      },
    })
    items = reduceRunEvent(items, {
      type: 'context_compression',
      content: '对话上下文摘要已就绪',
      metadata: {
        status: 'ready', run_id: 'run-1', trigger: 'occupancy',
        history_tokens_before: 80, absorbed_cards: 60, history_tokens_after: 20,
        memory_mode: 'background', memory_status: 'queued_after_commit',
      },
    })
    expect(items).toHaveLength(1)
    expect(items[0]).toMatchObject({
      kind: 'context_compression', status: 'ready', runId: 'run-1',
      historyTokensBefore: 80, absorbedCards: 60, historyTokensAfter: 20,
    })
  })

  it('确认撤回后沿用服务器返回的历史轮次基线', () => {
    const undone = { sessionId: 'session-1', remainingRounds: 4 }
    expect(resolveHistoryUserMessages('session-1', 'session-1', 5, undefined, null, undone)).toBe(4)
    expect(resolveHistoryUserMessages('session-1', 'session-1', 1, undefined, null, { sessionId: 'session-1', remainingRounds: 0 })).toBe(0)
    expect(resolveHistoryUserMessages('session-1', 'session-1', 5, undefined, { sessionId: 'session-1', remainingRounds: 4 }, undone)).toBe(4)
    expect(resolveHistoryUserMessages('session-2', 'session-1', 5, undefined, null, undone)).toBe(0)
    expect(resolveHistoryUserMessages('session-1', 'session-1', 5, 3, null, undone)).toBe(3)
  })

  it('停止请求返回成功状态，并把失败交给统一处理器', async () => {
    const onFailure = vi.fn()
    await expect(executeStopRequest(() => Promise.resolve(), onFailure)).resolves.toBe(true)
    expect(onFailure).not.toHaveBeenCalled()

    const error = new Error('cancel failed')
    await expect(executeStopRequest(() => Promise.reject(error), onFailure)).resolves.toBe(false)
    expect(onFailure).toHaveBeenCalledWith(error)
  })

  it('成功终态只清除本轮实际发送的附件，并保留运行期间新上传的文件', () => {
    const sent = { path: 'accounts.json', name: 'accounts.json', size: 12 }
    const uploadedDuringRun = { path: 'next.zip', name: 'next.zip', size: 24 }
    expect(removeSubmittedUploads([sent, uploadedDuringRun], [sent])).toEqual([uploadedDuringRun])
    expect(isSuccessfulRunCompletion({ type: 'done', metadata: { committed: true, status: 'completed' } })).toBe(true)
    expect(isSuccessfulRunCompletion({ type: 'done', metadata: { committed: true } })).toBe(false)
    expect(isSuccessfulRunCompletion({ type: 'done', metadata: { committed: true, status: 'limited' } })).toBe(false)
    expect(isSuccessfulRunCompletion({ type: 'done', metadata: { committed: true, status: 'cancelled' } })).toBe(false)
    expect(isSuccessfulRunCompletion({ type: 'done', metadata: { committed: true, status: 'paused' } })).toBe(false)
    expect(isSuccessfulRunCompletion({ type: 'done', metadata: { committed: true, status: 'rejected' } })).toBe(false)
    expect(isSuccessfulRunCompletion({ type: 'done', metadata: { committed: true, status: 'stopped' } })).toBe(false)
    expect(isSuccessfulRunCompletion({ type: 'error' })).toBe(false)
  })

  it('受限结束可播放完成音效，但未提交、未结束、取消或报错时不播放', () => {
    const limited = { status: 'limited', committed: true }
    expect(shouldPlayCompletionSound({ type: 'done', metadata: limited })).toBe(true)
    expect(shouldPlayCompletionSound({ type: 'error', metadata: limited })).toBe(false)
    expect(shouldPlayCompletionSound({ type: 'done', metadata: limited, error: { message: '异常' } })).toBe(false)
    for (const flags of [{ committed: false, retryable: true }, { terminal: false }, { cancelled: true }]) {
      expect(shouldPlayCompletionSound({ type: 'done', metadata: { ...limited, ...flags } })).toBe(false)
    }
    for (const status of ['partial', 'paused', 'stopped', 'cancelled', 'failed']) {
      expect(shouldPlayCompletionSound({ type: 'done', metadata: { status, committed: true } })).toBe(false)
    }
  })

  it('只有最终失败才播放失败音效，取消、暂停和受限结束不触发失败音效', () => {
    expect(isFailedRunCompletion({ type: 'done', metadata: { status: 'failed' } })).toBe(true)
    expect(isFailedRunCompletion({ type: 'done', metadata: { status: 'error' } })).toBe(true)
    expect(isFailedRunCompletion({ type: 'done', metadata: { status: 'cancelled' } })).toBe(false)
    expect(isFailedRunCompletion({ type: 'done', metadata: { status: 'cancelling' } })).toBe(false)
    expect(isFailedRunCompletion({ type: 'done', metadata: { status: 'paused' } })).toBe(false)
    expect(isFailedRunCompletion({ type: 'done', metadata: { status: 'pausing' } })).toBe(false)
    expect(isFailedRunCompletion({ type: 'done', metadata: { status: 'limited' } })).toBe(false)
    expect(isFailedRunCompletion({ type: 'error', metadata: { status: 'interrupted' } })).toBe(false)
    expect(isFailedRunCompletion({ type: 'error', error: { message: 'Provider error' } })).toBe(true)
    expect(isFailedRunCompletion({ type: 'error', metadata: { status: 'failed' }, error: { message: 'Provider error' } })).toBe(true)
  })

  it('区分带最终错误的 partial、正常的 partial 和重试过程', () => {
    const error = { code: 'missing_final_answer', message: '模型未返回有效的最终答复' }
    const partial = { status: 'partial', committed: true }
    expect(isFailedRunCompletion({ type: 'done', metadata: partial, error })).toBe(true)
    expect(isSuccessfulRunCompletion({ type: 'done', metadata: partial, error })).toBe(false)
    expect(isFailedRunCompletion({ type: 'done', metadata: partial })).toBe(false)
    expect(isFailedRunCompletion({ type: 'done', metadata: { ...partial, cancelled: true }, error })).toBe(false)
    expect(isFailedRunCompletion({ type: 'error', metadata: { committed: false, retryable: true }, error })).toBe(false)
    expect(isSuccessfulRunCompletion({ type: 'done', metadata: { status: 'completed' }, error })).toBe(false)
  })

  it('用户消息导航只收集真实用户气泡并保留历史绝对轮次', () => {
    const markers = buildUserMessageMarkers([
      { id: 'history_18_user', kind: 'message', role: 'user', content: '第十八轮问题' },
      { id: 'history_execution_19', kind: 'execution_marker', planId: 'plan_1' },
      { id: 'history_19_assistant_1', kind: 'message', role: 'assistant', content: '执行结果' },
      { id: 'user_live', kind: 'message', role: 'user', content: '最新问题' },
    ], 18)

    expect(markers).toEqual([
      { id: 'history_18_user', content: '第十八轮问题', integration_number: 18 },
      { id: 'user_live', content: '最新问题', integration_number: 20 },
    ])
  })

  it('完整发言索引与正文页按卡片去重，保留重复文本、纯附件和最新实时发言', () => {
    const markers = buildUserMessageMarkers([
      { id: 'history_new_user', kind: 'message', role: 'user', content: '重复问题', integrationNumber: 18 },
      { id: 'history_execution_19', kind: 'execution_marker', planId: 'plan' },
      { id: 'guide', kind: 'guidance', content: '过程引导', status: 'completed' },
      { id: 'live', kind: 'message', role: 'user', content: '最新问题' },
    ], 18, [
      { card_id: 'old', seq: 1, integration_number: 1, role: 'user', content: '重复问题' },
      { card_id: 'attachment', seq: 3, integration_number: 2, role: 'user', content: '',
        attachments: [{ asset_id: 'doc', name: 'notes.txt', media_kind: 'file', mime_type: 'text/plain',
          size: 0, checksum_sha256: '', scope: 'external', relative_path: '', available: false }] },
      { card_id: 'new', seq: 35, integration_number: 18, role: 'user', content: '重复问题' },
    ])
    expect(markers).toEqual([
      { id: 'history_old_user', content: '重复问题', integration_number: 1 },
      { id: 'history_attachment_user', content: '[附件] notes.txt', integration_number: 2 },
      { id: 'history_new_user', content: '重复问题', integration_number: 18 },
      { id: 'live', content: '最新问题', integration_number: 20 },
    ])
  })

  it('历史用户消息保留附件元数据，纯附件消息导航使用文件名', () => {
    const attachment = {
      asset_id: 'asset_history_image',
      name: 'board.png',
      media_kind: 'image' as const,
      mime_type: 'image/png',
      size: 128,
      checksum_sha256: 'abc',
      scope: 'file_upload' as const,
      relative_path: 'board.png',
      available: true,
    }
    const items = buildHistoryItems(cardHistory({
      user: 'kesepain', source: 'web', session_id: 's1',
      messages: [
        { role: 'user', content: '', attachments: [attachment] },
        { role: 'assistant', content: '已识别图片' },
      ],
      integrations: [], integration_traces: [],
    }))

    expect(items[0]).toMatchObject({
      id: 'history_card_s1_1_user', kind: 'message', role: 'user', content: '',
      attachments: [attachment],
    })
    expect(buildUserMessageMarkers(items)).toEqual([
      { id: 'history_card_s1_1_user', content: '[附件] board.png', integration_number: 1 },
    ])
  })

  it('task_plan 子代理结果生成独立任务计划记录项', () => {
    const event = {
      type: 'tool_call_result' as const,
      tool_call_id: 'call-plan',
      tool_name: 'subagent_dispatch',
      result: { ok: true, result: { plan: {
        plan_id: 'plan_12345678', title: '测试任务计划', description: '测试', status: 'pending',
        auto_accept: false, source: 'web', session_id: 's1', revision: 1,
        steps: [{ step_id: 'step_1', title: '第一步', description: '执行', status: 'pending', depends_on: [], critical: true }],
      } } },
    }
    const plan = extractPlanSummary(event.result)
    expect(plan).toMatchObject({ plan_id: 'plan_12345678', title: '测试任务计划' })
    const items = reduceRunEvent([], event)
    expect(items.map((item) => item.kind)).toEqual(['tool', 'task_plan'])
  })

  it('发送框只停靠最新的非终态任务计划', () => {
    const plan = (plan_id: string, status: string): PlanSummary => ({
      plan_id, title: plan_id, description: '', status, auto_accept: false, reminder: '', source: 'web', session_id: 's1',
      current_step: '', revision: 1, created_at: '', updated_at: '', progress: { completed: 0, total: 1, percent: 0 },
      steps: [{ step_id: 'step_1', title: '执行', description: '', status: 'pending', depends_on: [], critical: true, tool_name: '', started_at: '', finished_at: '' }],
    })
    expect(selectDockedPlan([plan('running-old', 'running'), plan('done', 'completed'), plan('pending-new', 'pending')])?.plan_id).toBe('pending-new')
    expect(selectDockedPlan([plan('done', 'completed'), plan('cancelled', 'cancelled')])).toBeUndefined()
    expect(selectDockedPlan([plan('failed', 'failed')])).toBeUndefined()
  })

  it('连续的计划创建、执行共用一轮，计划记录只归档一次', () => {
    const pendingPlan: PlanSummary = {
      plan_id: 'plan_12345678', title: '验收计划', description: '', status: 'pending', auto_accept: false, reminder: '', source: 'web', session_id: 's1',
      current_step: 'step_1', revision: 1, created_at: '', updated_at: '', progress: { completed: 0, total: 1, percent: 0 },
      steps: [{ step_id: 'step_1', title: '执行', description: '', status: 'pending', depends_on: [], critical: true, tool_name: '', started_at: '', finished_at: '' }],
    }
    const completedPlan: PlanSummary = {
      ...pendingPlan,
      status: 'completed',
      revision: 4,
      progress: { completed: 1, total: 1, percent: 100 },
      steps: [{ ...pendingPlan.steps[0], status: 'completed', finished_at: '2026-07-26T12:00:00+08:00' }],
    }
    const items: ChatItem[] = [
      { id: 'user-create', kind: 'message', role: 'user', content: '创建计划' },
      { id: 'created', kind: 'plan_creation', planId: pendingPlan.plan_id },
      { id: 'plan-create', kind: 'task_plan', plan: pendingPlan },
      { id: 'assistant-create', kind: 'message', role: 'assistant', content: '新计划已生成：完整步骤' },
      { id: 'usage-create', kind: 'usage', usage: { total_tokens: 10 } },
      { id: 'execute-plan', kind: 'execution_marker', planId: pendingPlan.plan_id },
      { id: 'assistant-result', kind: 'message', role: 'assistant', content: '计划执行完成' },
      { id: 'guidance-result', kind: 'guidance', content: '继续检查结果', status: 'completed', finalized: true },
      { id: 'usage-result', kind: 'usage', usage: { total_tokens: 20 } },
    ]

    const archived = archiveTerminalPlansInConversation(items, [pendingPlan, completedPlan])
    const blocks = groupConversationItems(archived)
    expect(blocks).toHaveLength(2)
    const executionTurn = blocks[1]
    if (executionTurn.kind !== 'assistant') throw new Error('expected a single assistant turn')
    expect(executionTurn.planId).toBe(pendingPlan.plan_id)
    expect(executionTurn.items.find((item) => item.kind === 'task_plan')).toMatchObject({ presentation: 'reference' })
    const sections = partitionAssistantTurnItems(executionTurn.items)
    expect(sections.usageItems.map((item) => item.id)).toEqual(['usage-create', 'usage-result'])
    expect(sections.planItems).toHaveLength(1)
    expect(sections.planItems[0]).toMatchObject({ plan: { plan_id: pendingPlan.plan_id, status: 'completed' }, presentation: 'record' })
    expect(sections.finalizedGuidance.map((item) => item.id)).toEqual(['guidance-result'])
    expect(groupConversationItems(archived.slice(archived.findIndex(item => item.kind === 'execution_marker')))[0].id)
      .toBe(executionTurn.id)

    const insertion = archived.findIndex(item => item.kind === 'execution_marker')
    const separated = groupConversationItems([
      ...archived.slice(0, insertion),
      { id: 'other-user', kind: 'message', role: 'user', content: '顺便问件别的事' },
      ...archived.slice(insertion),
    ])
    expect(separated.map(block => block.kind)).toEqual(['user', 'assistant', 'user', 'assistant'])
    expect(separated[1]).not.toHaveProperty('planTail')
    expect(separated[3]).toMatchObject({ id: executionTurn.id, planTail: true })
  })

  it('最近活动只保留用户未完成定时任务', () => {
    const base: CronTaskSummary = {
      task_id: 'user-task', title: '用户任务', user_defined: true, status: 'enabled', type: 'daily', time: '18:00',
      next_run_at: '2026-07-20T18:00:00+08:00', latest_run_at: '', created_at: '2026-07-20T12:00:00+08:00', last_state: 'never',
    }
    const items = buildScheduledTaskItems([
      base,
      { ...base, task_id: 'completed-task', title: '已完成单次任务', status: 'completed', type: 'once', next_run_at: '', last_state: 'completed' },
      { ...base, task_id: 'cancelled-task', title: '已取消任务', status: 'cancelled' },
      { ...base, task_id: 'disabled-task', title: '已停用任务', status: 'disabled' },
      { ...base, task_id: 'system-task', title: '系统维护', user_defined: false },
      { ...base, task_id: 'paused', status: 'paused' },
      { ...base, task_id: 'missing', next_run_at: '' },
      { ...base, task_id: 'invalid', next_run_at: 'invalid' },
      { ...base, task_id: 'past', next_run_at: '2026-07-20T11:59:59+08:00' },
      { ...base, task_id: 'retry', status: 'retry_wait', retry_at: '2026-07-20T13:00:00+08:00' },
      { ...base, task_id: 'later', type: 'once', next_run_at: '2026-07-20T11:00:00Z' },
    ], Date.parse(base.created_at))
    expect(items.map(item => item.id)).toEqual(['retry', 'user-task', 'later'])
    expect(items[0].status).toBe('retry_wait')
    expect(items[1]).toMatchObject({ title: '用户任务', status: 'enabled' })
    expect(items[2].schedule).toBe('单次')
  })

  it('最近活动只保留本轮实际注入的感知来源', () => {
    const base: SenseSourceSummary = {
      id: 'active', name: 'active', display_name: '运行时感知', description: '', layer: 'global', enabled: true,
      whitelisted: true, active_for_main_agent: true, status: 'active', data_md: 'sense.md', recent_update: '2026-07-20 12:00:00',
      health: '正常', valid: true, error: '', start_update: '', files: 1, registered_items: 1, injected_items: 1,
      data_items: ['sense.md'], value_preview: 'CPU 23%', collected_markdown: 'CPU 23%', injected_markdown: '[active]\nCPU 23%', injected_tokens: 5, update_interval: '旧字段', update_interval_seconds: 5, updated_at: 1,
    }
    const items = buildSenseDataItems([
      base,
      { ...base, id: 'not-injected', injected_items: 0 },
      { ...base, id: 'filtered', active_for_main_agent: false, status: 'filtered' },
    ])
    expect(items).toHaveLength(1)
    expect(items[0]).toMatchObject({ id: 'active', value: 'CPU 23%', updateInterval: '每 5 秒', injected: true })
    expect(formatSenseUpdateInterval(3600)).toBe('每 1 小时')
    expect(formatSenseUpdateInterval(90)).toBe('每 90 秒')
    expect(formatSenseUpdateInterval(0)).toBe('')
  })

  it('仅在视口接近底部时自动跟随流式输出', () => {
    expect(isNearScrollBottom({ scrollHeight: 1000, scrollTop: 610, clientHeight: 300 })).toBe(true)
    expect(isNearScrollBottom({ scrollHeight: 1000, scrollTop: 400, clientHeight: 300 })).toBe(false)
  })

  it('把同一轮思考、工具、正文和统计组合到一个稳定的智能体回复容器', () => {
    const items: ChatItem[] = [
      { id: 'user-1', kind: 'message', role: 'user', content: '请检查' },
      { id: 'reasoning-1', kind: 'reasoning', content: '分析中', streaming: true },
      { id: 'tool-1', kind: 'tool', callId: 'call-1', name: 'shell', status: 'running' },
      { id: 'assistant-1', kind: 'message', role: 'assistant', content: '检查完成', streaming: true },
      { id: 'usage-1', kind: 'usage', usage: { total_tokens: 12 } },
    ]
    const blocks = groupConversationItems(items)
    expect(blocks).toHaveLength(2)
    expect(blocks[0]).toMatchObject({ id: 'user-1', kind: 'user' })
    expect(blocks[1]).toMatchObject({
      id: 'assistant_turn_user-1_1',
      kind: 'assistant',
      items: [
        { id: 'reasoning-1' },
        { id: 'tool-1' },
        { id: 'assistant-1' },
        { id: 'usage-1' },
      ],
    })
  })

  it('历史中的计划执行控制提示只生成执行标记，不显示伪用户气泡', () => {
    const items = buildHistoryItems(cardHistory({
      user: 'kesepain',
      source: 'web',
      session_id: 's1',
      messages: [
        { role: 'user', content: '【任务计划连续执行】\n计划 ID：plan_12345678\n起始步骤：step_1' },
        { role: 'assistant', content: '计划已经执行完成。' },
      ],
      integrations: [],
      integration_traces: [],
    }))

    expect(items).toMatchObject([
      { kind: 'execution_marker', planId: 'plan_12345678' },
      { kind: 'message', role: 'assistant', content: '计划已经执行完成。' },
    ])
    const blocks = groupConversationItems(items)
    expect(blocks).toHaveLength(1)
    expect(blocks[0]).toMatchObject({ kind: 'assistant' })
    expect(blocks.some((block) => block.kind === 'user')).toBe(false)
  })

  it('流式合并正文和思考', () => {
    let items: ChatItem[] = []
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '思' })
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '考' })
    items = reduceRunEvent(items, { type: 'text_delta', content: '你' })
    items = reduceRunEvent(items, { type: 'text_delta', content: '好' })
    expect(items).toHaveLength(2)
    expect(items[0]).toMatchObject({ kind: 'reasoning', content: '思考' })
    expect(items[1]).toMatchObject({ kind: 'message', content: '你好' })
  })

  it('连续工具调用期间复用同一个思考卡片，最终正文结束该卡片', () => {
    let items: ChatItem[] = []
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '先检查。' })
    items = reduceRunEvent(items, { type: 'tool_call_start', tool_call_id: 'c1', tool_name: 'file' })
    items = reduceRunEvent(items, { type: 'tool_call_result', tool_call_id: 'c1', tool_name: 'file', result: { ok: true } })
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '再判断。' })
    items = reduceRunEvent(items, { type: 'tool_call_start', tool_call_id: 'c2', tool_name: 'shell' })
    items = reduceRunEvent(items, { type: 'tool_call_result', tool_call_id: 'c2', tool_name: 'shell', result: { ok: true } })
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '最后核对。' })
    items = reduceRunEvent(items, { type: 'tool_call_start', tool_call_id: 'c3', tool_name: 'file' })
    items = reduceRunEvent(items, { type: 'tool_call_result', tool_call_id: 'c3', tool_name: 'file', result: { ok: true } })
    items = reduceRunEvent(items, { type: 'text_delta', content: '最终正文' })
    items = reduceRunEvent(items, { type: 'done', metadata: { status: 'completed' }, usage: { total_tokens: 1 } })

    expect(items.map((item) => item.kind)).toEqual([
      'reasoning', 'tool', 'tool', 'tool', 'message', 'usage',
    ])
    expect(items[0]).toMatchObject({
      kind: 'reasoning',
      content: '先检查。再判断。最后核对。',
      streaming: false,
    })
    expect(items[4]).toMatchObject({ kind: 'message', content: '最终正文', streaming: false, level: 'final' })
  })

  it('无 item 身份时，临时正文结束前一思考组，后续工具共享新的思考组', () => {
    let items: ChatItem[] = []
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '第一段思考' })
    items = reduceRunEvent(items, { type: 'tool_call_start', tool_call_id: 'c1', tool_name: 'file' })
    items = reduceRunEvent(items, { type: 'tool_call_result', tool_call_id: 'c1', tool_name: 'file', result: { ok: true } })
    items = reduceRunEvent(items, { type: 'text_delta', content: '临时正文' })
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '第二段思考' })
    items = reduceRunEvent(items, { type: 'tool_call_start', tool_call_id: 'c2', tool_name: 'shell' })
    items = reduceRunEvent(items, { type: 'tool_call_result', tool_call_id: 'c2', tool_name: 'shell', result: { ok: true } })
    items = reduceRunEvent(items, { type: 'tool_call_start', tool_call_id: 'c3', tool_name: 'file' })
    items = reduceRunEvent(items, { type: 'tool_call_result', tool_call_id: 'c3', tool_name: 'file', result: { ok: true } })
    items = reduceRunEvent(items, { type: 'text_delta', content: '最终正文' })
    items = reduceRunEvent(items, { type: 'done', metadata: { status: 'completed' }, usage: { total_tokens: 1 } })

    expect(items.map((item) => item.kind)).toEqual([
      'reasoning', 'tool', 'message', 'reasoning', 'tool', 'tool', 'message', 'usage',
    ])
    expect(items[0]).toMatchObject({
      kind: 'reasoning', content: '第一段思考', streaming: false,
    })
    expect(items[2]).toMatchObject({
      kind: 'message', content: '临时正文', streaming: false, level: 'interim',
    })
    expect(items[3]).toMatchObject({
      kind: 'reasoning', content: '第二段思考', streaming: false,
    })
    expect(items[6]).toMatchObject({ kind: 'message', content: '最终正文', streaming: false, level: 'final' })
  })

  it('同一 reasoning item 跨阶段正文原位续写，不同 item 另开卡片', () => {
    // Real captured sequence: one response emits reasoning, a commentary block,
    // then MORE of the same reasoning item; the next response (after tools)
    // emits a different item. The first must stay one card, the second must not
    // inherit its tail.
    const r1 = { request_id: 'req_1', response_id: 'resp_1', item_id: 'rs_1' }
    const r2 = { request_id: 'req_2', response_id: 'resp_2', item_id: 'rs_2' }
    let items: ChatItem[] = []
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '先看当前工作区状态和远程', ...r1 })
    items = reduceRunEvent(items, { type: 'text_delta', content: '先确认现场状态，再往下查。' })
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '状态，然后读关键代码。', ...r1 })
    items = reduceRunEvent(items, { type: 'tool_call_start', tool_call_id: 'c1', tool_name: 'shell' })
    items = reduceRunEvent(items, { type: 'tool_call_result', tool_call_id: 'c1', tool_name: 'shell', result: { ok: true } })
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '状态干净。现在开始查那个竞态。', ...r2 })

    const reasoning = items.filter((item) => item.kind === 'reasoning')
    expect(reasoning).toHaveLength(2)
    // Same item: one card, complete text, original id preserved.
    expect(reasoning[0]).toMatchObject({
      kind: 'reasoning', content: '先看当前工作区状态和远程状态，然后读关键代码。',
      providerItemId: 'rs_1', providerResponseId: 'resp_1',
    })
    // Different item: own card, no tail from the first.
    expect(reasoning[1]).toMatchObject({
      kind: 'reasoning', content: '状态干净。现在开始查那个竞态。',
      providerItemId: 'rs_2', providerResponseId: 'resp_2',
    })
    expect(reasoning[0].kind === 'reasoning' && reasoning[0].content).not.toContain('状态干净')
  })

  it('同响应内不同 item 各开卡片，同 item 不同响应也不合并', () => {
    let items: ChatItem[] = []
    items = reduceRunEvent(items, {
      type: 'reasoning_delta', content: '甲', request_id: 'req_1', response_id: 'resp_1', item_id: 'rs_a',
    })
    items = reduceRunEvent(items, {
      type: 'reasoning_delta', content: '乙', request_id: 'req_1', response_id: 'resp_1', item_id: 'rs_b',
    })
    items = reduceRunEvent(items, {
      type: 'reasoning_delta', content: '丙', request_id: 'req_2', response_id: 'resp_2', item_id: 'rs_a',
    })
    expect(items.map((item) => item.kind === 'reasoning' && item.content)).toEqual(['甲', '乙', '丙'])
  })

  it('重试后即使用相同 identity 也不合并', () => {
    const identity = { request_id: 'req_1', response_id: 'resp_1', item_id: 'rs_1' }
    let items: ChatItem[] = []
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '第一次尝试', ...identity })
    items = resetProviderResponseForRetry(items, {
      type: 'error', metadata: {
        partial_response: true, failed_attempt: 1, next_attempt: 2, failed_request_id: 'req_1',
      },
    })
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '第二次尝试', ...identity })
    const reasoning = items.filter((item) => item.kind === 'reasoning' && item.content)
    expect(reasoning.map((item) => item.kind === 'reasoning' && item.content))
      .toEqual(['第一次尝试', '第二次尝试'])
  })

  it('空 reasoning_delta 不建卡也不改动已有项', () => {
    let items: ChatItem[] = []
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '已有思考' })
    const before = items
    items = reduceRunEvent(items, { type: 'reasoning_delta', metadata: { phase: 'subagent', status: 'running' } })
    expect(items).toBe(before)
  })

  it('按 tool_call_id 配对开始和结果', () => {
    let items: ChatItem[] = reduceRunEvent([], { type: 'tool_call_start', tool_call_id: 'c1', tool_name: 'time', arguments: { zone: 'local' } })
    items = reduceRunEvent(items, { type: 'tool_call_result', tool_call_id: 'c1', tool_name: 'time', result: { ok: false }, metadata: { status: 'failed', elapsed_ms: 12 } })
    expect(items[0]).toMatchObject({ kind: 'tool', callId: 'c1', status: 'error', result: { ok: false }, elapsedMs: 12 })
  })

  it.each(['timed_out_running', 'failed'])('保留超时后未确认退出的工具回执，不随响应结束改成失败：%s', (status) => {
    const receipt = { ok: false, error: { message: '线程尚未退出', still_running: true } }
    const items = reduceRunEvent(
      reduceRunEvent([], { type: 'tool_call_start', tool_call_id: 'c1', tool_name: 'file' }),
      { type: 'tool_call_result', tool_call_id: 'c1', result: receipt, metadata: { status, elapsed_ms: 300000 } },
    )
    expect(items[0]).toMatchObject({ status: 'still_running', result: receipt, elapsedMs: 300000 })
    for (const event of [
      { type: 'done', metadata: { status: 'limited' } },
      { type: 'error', error: { message: '连接断开' } },
    ] satisfies RunEvent[]) {
      expect(reduceRunEvent(items, event)[0]).toMatchObject({ status: 'still_running', result: receipt })
    }
    expect(finalizeCurrentRoundItems(items, { message: '响应结束' })[0]).toMatchObject({
      status: 'still_running', result: receipt,
    })
  })

  it('历史恢复保留超时后未确认退出，已确认终止的超时仍为失败', () => {
    const items = buildHistoryItems(cardHistory({
      user: 'alice', source: 'web', session_id: 's1',
      messages: [{ role: 'user', content: '执行工具' }, { role: 'assistant', content: '部分完成' }],
      integrations: [],
      integration_traces: [{
        integration_number: 1, reasoning: '', tools: [
          { call_id: 'c1', name: 'file', status: 'timed_out_running', arguments_text: '{}', arguments_truncated: false, result_text: '{"ok":false}', result_truncated: false, elapsed_ms: 300000 },
          { call_id: 'c2', name: 'subagent_dispatch', status: 'failed', arguments_text: '{}', arguments_truncated: false, result_text: '{"ok":false,"error":{"timeout":true}}', result_truncated: false, elapsed_ms: 1000 },
        ],
      }],
    }))
    expect(items.filter((item) => item.kind === 'tool')).toMatchObject([
      { name: 'file', status: 'still_running' }, { name: 'subagent_dispatch', status: 'error' },
    ])
  })

  it('新 Run 的正文、思考和同名工具结果不会写回旧边界', () => {
    let items: ChatItem[] = [
      { id: 'u1', kind: 'message', role: 'user', content: '第一次请求' },
      { id: 'r1', kind: 'reasoning', content: '旧思考', streaming: true },
      { id: 't1', kind: 'tool', callId: 'shared-call', name: 'file', status: 'running' },
      { id: 'a1', kind: 'message', role: 'assistant', content: '旧正文', streaming: true },
      { id: 'e1', kind: 'error', content: '连接中断' },
      { id: 'u2', kind: 'message', role: 'user', content: '重新发送' },
    ]

    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '新思考' })
    items = reduceRunEvent(items, { type: 'text_delta', content: '新正文' })
    items = reduceRunEvent(items, { type: 'tool_call_start', tool_call_id: 'shared-call', tool_name: 'shell' })
    items = reduceRunEvent(items, { type: 'tool_call_result', tool_call_id: 'shared-call', tool_name: 'shell', result: { ok: true } })

    expect(items.find((item) => item.id === 'r1')).toMatchObject({ content: '旧思考', streaming: true })
    expect(items.find((item) => item.id === 'a1')).toMatchObject({ content: '旧正文', streaming: true })
    expect(items.find((item) => item.id === 't1')).toMatchObject({ status: 'running', name: 'file' })
    const currentItems = items.slice(items.findIndex((item) => item.id === 'u2') + 1)
    expect(currentItems).toEqual(expect.arrayContaining([
      expect.objectContaining({ kind: 'reasoning', content: '新思考' }),
      expect.objectContaining({ kind: 'tool', callId: 'shared-call', name: 'shell', status: 'success' }),
      expect.objectContaining({ kind: 'message', role: 'assistant', content: '新正文' }),
    ]))
  })

  it('异常终态只固化当前边界并结束当前运行中工具', () => {
    const items: ChatItem[] = [
      { id: 'u1', kind: 'message', role: 'user', content: '旧请求' },
      { id: 'r1', kind: 'reasoning', content: '旧残留', streaming: true },
      { id: 'u2', kind: 'message', role: 'user', content: '当前请求' },
      { id: 'r2', kind: 'reasoning', content: '当前思考', streaming: true },
      { id: 't2', kind: 'tool', callId: 'call-2', name: 'shell', status: 'running' },
      { id: 'a2', kind: 'message', role: 'assistant', content: '当前正文', streaming: true },
    ]

    const finalized = finalizeCurrentRoundItems(items, {
      message: '响应中断',
      exception_type: 'ClientStreamError',
    })

    expect(finalized.find((item) => item.id === 'r1')).toMatchObject({ streaming: true })
    expect(finalized.find((item) => item.id === 'r2')).toMatchObject({ streaming: false })
    expect(finalized.find((item) => item.id === 'a2')).toMatchObject({ streaming: false })
    expect(finalized.find((item) => item.id === 't2')).toMatchObject({
      status: 'error',
      result: { ok: false, error: { exception_type: 'ClientStreamError' } },
    })
  })

  it('自动重试时保留失败尝试快照并开启新的尝试边界', () => {
    const userItem: Extract<ChatItem, { kind: 'message' }> = {
      id: 'u1', kind: 'message', role: 'user', content: '执行任务',
    }
    const items: ChatItem[] = [
      userItem,
      { id: 'r1', kind: 'reasoning', content: '旧思考', streaming: true },
      { id: 't1', kind: 'tool', callId: 'c1', name: 'shell', status: 'error' },
      { id: 'a1', kind: 'message', role: 'assistant', content: '旧正文', streaming: false },
      { id: 'e1', kind: 'error', content: '旧错误' },
    ]

    const retried = resetCurrentRoundItemsForRetry(items, 1, 2, 7)
    expect(retried).toEqual([
      userItem,
      { id: 'retry_boundary_u1_7_snapshot', kind: 'retry_boundary', attempt: 1, phase: 'snapshot' },
      { id: 'r1', kind: 'reasoning', content: '旧思考', streaming: false },
      { id: 't1', kind: 'tool', callId: 'c1', name: 'shell', status: 'error' },
      { id: 'a1', kind: 'message', role: 'assistant', content: '旧正文', streaming: false },
      { id: 'e1', kind: 'error', content: '旧错误' },
      { id: 'retry_boundary_u1_7_active', kind: 'retry_boundary', attempt: 2, phase: 'active' },
    ])

    const nextAttempt = reduceRunEvent(retried, {
      type: 'tool_call_start',
      tool_call_id: 'c1',
      tool_name: 'shell',
      arguments: { value: 'new' },
    })
    expect(nextAttempt.filter((item) => item.kind === 'tool')).toHaveLength(2)
    expect(nextAttempt.at(-1)).toMatchObject({ kind: 'tool', callId: 'c1', status: 'running' })
  })

  it('模型请求恢复只封存中断正文，保留仍在执行的工具和子任务', () => {
    const runningTool: ChatItem = { id: 'tool-live', kind: 'tool', callId: 'call-live', name: 'shell', status: 'running' }
    const progress: ChatItem = { id: 'child-live', kind: 'subagent_progress', callId: 'child', agent: 'worker', status: 'running', iteration: 1, toolName: '', toolCount: 0, nextAttempt: 0 }
    const items: ChatItem[] = [
      { id: 'u1', kind: 'message', role: 'user', content: '继续任务' },
      runningTool,
      progress,
      { id: 'partial', kind: 'message', role: 'assistant', content: '中断的片段', streaming: true },
    ]
    const retried = resetProviderResponseForRetry(items, {
      type: 'retrying', metadata: { phase: 'provider', partial_response: true,
        failed_request_id: 'req_failed', failed_attempt: 2, next_attempt: 3 },
    })
    expect(retried.find(item => item.id === runningTool.id)).toBe(runningTool)
    expect(retried.find(item => item.id === progress.id)).toBe(progress)
    expect(retried.find(item => item.id === 'partial')).toMatchObject({ streaming: false })
    const next = reduceRunEvent(retried, { type: 'text_delta', content: '恢复后的正文' })
    expect(next.at(-1)).toMatchObject({ content: '恢复后的正文', streaming: true })
    expect(next.find(item => item.id === 'partial')).toMatchObject({ content: '中断的片段' })
  })

  it('没有部分输出的模型重试不改动现有对话项', () => {
    const items: ChatItem[] = [{ id: 'u1', kind: 'message', role: 'user', content: '继续任务' }]
    expect(resetProviderResponseForRetry(items, {
      type: 'retrying', metadata: { phase: 'provider', partial_response: false },
    })).toBe(items)
  })

  it('Provider error 事件统一收束当前思考、正文和工具', () => {
    const items = reduceRunEvent([
      { id: 'u1', kind: 'message', role: 'user', content: '执行任务' },
      { id: 'r1', kind: 'reasoning', content: '正在分析', streaming: true },
      { id: 't1', kind: 'tool', callId: 'call-1', name: 'shell', status: 'running' },
      { id: 'a1', kind: 'message', role: 'assistant', content: '部分正文', streaming: true },
    ], {
      type: 'error',
      error: { message: 'Provider 连接失败', exception_type: 'ProviderConnectionError' },
    })

    expect(items.find((item) => item.id === 'r1')).toMatchObject({ streaming: false })
    expect(items.find((item) => item.id === 'a1')).toMatchObject({ streaming: false })
    expect(items.find((item) => item.id === 't1')).toMatchObject({
      status: 'error',
      result: { ok: false, error: { exception_type: 'ProviderConnectionError' } },
    })
    expect(items.at(-1)).toMatchObject({ kind: 'error', content: 'Provider 连接失败' })
  })

  it('同一排队消息重试时清除该边界后的失败尝试', () => {
    const userItem: Extract<ChatItem, { kind: 'message' }> = {
      id: 'next_turn_1',
      kind: 'message',
      role: 'user',
      content: '停止后继续',
    }
    const failedAttempt: ChatItem[] = [
      userItem,
      { id: 'r1', kind: 'reasoning', content: '失败思考', streaming: false },
      { id: 't1', kind: 'tool', callId: 'call-1', name: 'shell', status: 'error' },
      { id: 'a1', kind: 'message', role: 'assistant', content: '失败正文', streaming: false },
      { id: 'e1', kind: 'error', content: '发送失败' },
    ]

    expect(prepareRunUserMessage(failedAttempt, userItem, true)).toEqual([userItem])
    expect(prepareRunUserMessage(failedAttempt, userItem, false)).toEqual(failedAttempt)
  })

  it('逐条确认运行中引导并在本轮结束时固化全部状态', () => {
    let items: ChatItem[] = [
      { id: 'u1', kind: 'message', role: 'user', content: '开始执行' },
      { id: 'g1', kind: 'guidance', content: '先检查目录', status: 'queued' },
      { id: 'g2', kind: 'guidance', content: '结果放入临时区', status: 'queued' },
    ]
    items = reduceRunEvent(items, { type: 'guidance_applied', metadata: { guidance: ['先检查目录'] } })
    expect(items[1]).toMatchObject({ kind: 'guidance', status: 'accepted' })
    expect(items[2]).toMatchObject({ kind: 'guidance', status: 'queued' })

    items = reduceRunEvent(items, { type: 'done', metadata: { guidance_count: 1 } })
    expect(items[1]).toMatchObject({ kind: 'guidance', status: 'completed', finalized: true })
    expect(items[2]).toMatchObject({ kind: 'guidance', status: 'not_applied', finalized: true })
  })

  it('历史中的未投递引导不能在刷新后显示为成功', () => {
    const items = buildHistoryItems(cardHistory({
      user: 'alice', source: 'web', session_id: 'scope',
      messages: [{ role: 'user', content: 'start' },
        { role: 'user', level: 'guidance', integration_number: 1, guidance_id: 'late', content: 'late revision' },
        { role: 'assistant', content: 'done' }],
      integrations: [{
        integration_number: 1, usage: {}, elapsed_ms: 1, tool_calls: 0, guidance: [],
        guidance_details: [{ id: 'late', text: 'late revision', status: 'not_applied', ok: false }],
      }], integration_traces: [],
    }))
    expect(items.find(item => item.kind === 'guidance')).toMatchObject({
      guidanceId: 'late', status: 'not_applied', finalized: true,
    })
  })

  it('终态按 id 区分重复文本的成功与未投递引导', () => {
    const items: ChatItem[] = [
      { id: 'late', guidanceId: 'late', kind: 'guidance', content: 'same', status: 'queued' },
      { id: 'applied', guidanceId: 'applied', kind: 'guidance', content: 'same', status: 'queued' },
    ]
    const result = reduceRunEvent(items, { type: 'done', metadata: {
      guidance_count: 1, guidance_details: [
        { id: 'applied', status: 'applied', ok: true },
        { id: 'late', status: 'not_applied', ok: false },
      ],
    } })
    expect(result[0]).toMatchObject({ status: 'not_applied' })
    expect(result[1]).toMatchObject({ status: 'completed' })
  })

  it('终态有精确 id 明细时不能用计数确认另一个未匹配的引导', () => {
    const items: ChatItem[] = [
      { id: 'late', guidanceId: 'late', kind: 'guidance', content: 'same', status: 'queued' },
      { id: 'used', guidanceId: 'used', kind: 'guidance', content: 'same', status: 'queued' },
    ]
    const result = reduceRunEvent(items, { type: 'done', metadata: {
      guidance_count: 1, guidance_details: [{ id: 'used', status: 'applied', ok: true }],
    } })
    expect(result[0]).toMatchObject({ status: 'not_applied' })
    expect(result[1]).toMatchObject({ status: 'completed' })
  })

  it('延迟引导只按自己的确认回执生效，不用同名文本或计数推断', () => {
    const items: ChatItem[] = [
      { id: 'alt', guidanceId: 'alt', kind: 'guidance', content: 'same', mode: 'background', status: 'queued' },
      { id: 'ctrl', guidanceId: 'ctrl', kind: 'guidance', content: 'same', mode: 'interrupt', status: 'queued' },
    ]
    const legacy = reduceRunEvent(items, { type: 'guidance_applied', metadata: { guidance: ['same'] } })
    expect(legacy[0]).toMatchObject({ status: 'queued' })
    expect(legacy[1]).toMatchObject({ status: 'accepted' })
    expect(reduceRunEvent(items, { type: 'done', metadata: { guidance_count: 1 } })[0]).toMatchObject({
      status: 'not_applied', finalized: true,
    })
    const confirmed = reduceRunEvent([{ ...items[0], status: 'submitting' } as ChatItem], {
      type: 'guidance_applied', metadata: { id: 'alt', status: 'applied' },
    })
    expect(confirmed[0]).toMatchObject({ status: 'accepted' })
  })

  it('最终 error 中明确未投递的明细优先于前一次尝试的 accepted 状态', () => {
    const items: ChatItem[] = [
      { id: 'late', guidanceId: 'late', kind: 'guidance', content: 'revision', status: 'accepted' },
    ]
    const result = reduceRunEvent(items, { type: 'error', error: { message: 'offline' }, metadata: {
      committed: true, guidance_details: [{ id: 'late', status: 'not_applied', ok: false }],
    } })
    expect(result[0]).toMatchObject({ status: 'not_applied', finalized: true })
  })

  it('按 guidance id 确认重复文本的多媒体引导并保留附件', () => {
    const attachment = {
      asset_id: 'asset_video', name: 'clip.mp4', media_kind: 'video' as const,
      mime_type: 'video/mp4', size: 12, checksum_sha256: '',
      scope: 'file_upload' as const, relative_path: 'clip.mp4', available: true,
    }
    const items: ChatItem[] = [
      { id: 'one', guidanceId: 'guidance_one', kind: 'guidance', content: '继续', status: 'queued' },
      { id: 'two', guidanceId: 'guidance_two', kind: 'guidance', content: '继续', status: 'queued' },
    ]

    const reduced = reduceRunEvent(items, {
      type: 'guidance_applied',
      metadata: {
        guidance: ['继续'],
        guidance_details: [{ id: 'guidance_two', text: '继续', uploaded_files: [attachment] }],
      },
    })

    expect(reduced[0]).toMatchObject({ status: 'queued' })
    expect(reduced[1]).toMatchObject({ status: 'accepted', attachments: [attachment] })
  })

  it('按到达顺序保留阶段正文、工具和后续思考', () => {
    let items: ChatItem[] = [{ id: 'u1', kind: 'message', role: 'user', content: '请处理' }]
    items = reduceRunEvent(items, { type: 'text_delta', content: '最终正文' })
    items = reduceRunEvent(items, { type: 'tool_call_start', tool_call_id: 'c1', tool_name: 'file' })
    items = reduceRunEvent(items, { type: 'reasoning_delta', content: '先分析问题' })
    items = reduceRunEvent(items, { type: 'tool_call_result', tool_call_id: 'c1', tool_name: 'file', result: { ok: true } })
    items = reduceRunEvent(items, { type: 'done', usage: { total_tokens: 12 } })

    expect(items.map((item) => item.kind)).toEqual(['message', 'message', 'tool', 'reasoning', 'usage'])
    expect(items[1]).toMatchObject({ kind: 'message', role: 'assistant', content: '最终正文', streaming: false })
    expect(items[2]).toMatchObject({ kind: 'tool', callId: 'c1', status: 'success' })
    expect(items[3]).toMatchObject({ kind: 'reasoning', content: '先分析问题', streaming: false })
  })

  it('从已提交历史恢复思考按钮和始终可见的工具卡片', () => {
    const items = buildHistoryItems(cardHistory({
      user: 'kesepain',
      source: 'web',
      session_id: 's1',
      messages: [
        { role: 'user', content: '检查状态' },
        { role: 'assistant', content: '检查完成' },
      ],
      integrations: [{ integration_number: 1, usage: { total_tokens: 12 }, elapsed_ms: 20, tool_calls: 1, guidance: [] }],
      integration_traces: [{
        integration_number: 1,
        reasoning: '先分析',
        tools: [{
          call_id: 'c1', name: 'shell', status: 'success', elapsed_ms: 12,
          arguments_text: '{"command":"status"}', arguments_truncated: false,
          result_text: 'ok', result_truncated: false,
        }],
      }],
    }))

    expect(items.map((item) => item.kind)).toEqual(['message', 'reasoning', 'tool', 'message', 'usage'])
    expect(items[1]).toMatchObject({ kind: 'reasoning', content: '先分析', streaming: false })
    expect(items[2]).toMatchObject({ kind: 'tool', callId: 'c1', argumentsText: '{"command":"status"}', resultText: 'ok' })
  })

  it('历史跳过空串和纯空白正文，保留相邻的非空 interim 原文', () => {
    const items = buildHistoryItems(cardHistory({
      messages: [
        { role: 'assistant', level: 'interim', content: '' },
        { role: 'assistant', level: 'interim', content: ' \t\n' },
        { role: 'assistant', level: 'interim', content: '  第一段正文\n' },
        { role: 'assistant', level: 'interim', content: '第二段正文' },
      ],
    }))

    expect(items).toMatchObject([
      { kind: 'message', role: 'assistant', level: 'interim', content: '  第一段正文\n' },
      { kind: 'message', role: 'assistant', level: 'interim', content: '第二段正文' },
    ])
  })

  it('历史空正文切断后续思考的续写归属', () => {
    const items = buildHistoryItems(cardHistory({
      messages: [
        { role: 'assistant', level: 'interim', content: '', reasoning: '第一段思考' },
        { role: 'assistant', level: 'interim', content: '' },
        { role: 'assistant', level: 'interim', content: '', reasoning: '第二段思考' },
      ],
    }))

    expect(items).toMatchObject([
      { kind: 'reasoning', content: '第一段思考', streaming: false },
      { kind: 'reasoning', content: '第二段思考', streaming: false },
    ])
  })

  it('历史恢复时按助手卡片边界分割思考并保留工具顺序', () => {
    const integrationId = 'i_1'
    const createdAt = '2026-11-04T00:00:00Z'
    const assistantCard = (
      seq: number,
      content: string,
      reasoning: string,
      level: 'interim' | 'final' = 'interim',
    ): HistoryResponse['cards'][number] => ({
      card_id: `card_${seq}`,
      integration_id: integrationId,
      seq,
      raw_kind: 'agent_text',
      raw_level: level,
      created_at: createdAt,
      message: { role: 'assistant', content, reasoning },
    })
    const toolCard = (seq: number, callId: string): HistoryResponse['cards'][number] => ({
      card_id: `card_${seq}`,
      integration_id: integrationId,
      seq,
      raw_kind: 'tool_result',
      raw_level: null,
      created_at: createdAt,
      tool: {
        call_id: callId,
        execution_id: `exec_${callId}`,
        seq,
        name: 'file',
        status: 'success',
        elapsed_ms: 10,
        arguments_text: '{}',
        arguments_truncated: false,
        result_text: '{"ok":true}',
        result_truncated: false,
      },
    })
    const cards: HistoryResponse['cards'] = [
      {
        card_id: 'card_1', integration_id: integrationId, seq: 1,
        raw_kind: 'user_text', raw_level: 'initial', created_at: createdAt,
        message: { role: 'user', content: '处理任务' },
      },
      assistantCard(2, '', '第一段思考'),
      toolCard(3, 'c1'),
      assistantCard(4, '', '第二段思考'),
      toolCard(5, 'c2'),
      assistantCard(6, '临时正文', ''),
      assistantCard(7, '', '正文后的思考'),
      toolCard(8, 'c3'),
      assistantCard(9, '最终正文', '', 'final'),
    ]
    const items = buildHistoryItems(cardHistory({
      session_id: 'history-thinking-groups',
      cards,
      messages: [],
      integrations: [{
        integration_id: integrationId,
        integration_number: 1,
        response_closed: true,
        last_seq: 9,
        usage: { total_tokens: 3 },
        elapsed_ms: 100,
        tool_calls: 3,
        guidance: [],
      }],
    }))

    expect(items.map((item) => item.kind)).toEqual([
      'message', 'reasoning', 'tool', 'reasoning', 'tool', 'message', 'reasoning', 'tool', 'message', 'usage',
    ])
    expect(items[1]).toMatchObject({ kind: 'reasoning', content: '第一段思考', streaming: false })
    expect(items[3]).toMatchObject({ kind: 'reasoning', content: '第二段思考', streaming: false })
    expect(items[5]).toMatchObject({ kind: 'message', content: '临时正文', level: 'interim' })
    expect(items[6]).toMatchObject({ kind: 'reasoning', content: '正文后的思考', streaming: false })
    expect(items[8]).toMatchObject({ kind: 'message', content: '最终正文', level: 'final' })
  })

  it('合并向上分页结果并保留绝对轮次和稳定消息标识', () => {
    const latest = cardHistory({
      user: 'kesepain', source: 'web' as const, session_id: 's1',
      messages: [
        { role: 'user' as const, content: '第 21 轮' },
        { role: 'assistant' as const, content: '第 21 轮回复' },
      ],
      integrations: [{ integration_number: 21, usage: { total_tokens: 21 }, elapsed_ms: 21, tool_calls: 0, guidance: [] }],
      integration_traces: [{ integration_number: 21, reasoning: '思考 21', tools: [] }],
      pagination: { limit: 20, integration_count: 21, first_seq: 61, first_integration_number: 21, last_integration_number: 21, has_more_before: true, next_before: 21 },
    })
    const earlier = cardHistory({
      user: 'kesepain', source: 'web' as const, session_id: 's1',
      messages: [
        { role: 'user' as const, content: '第 1 轮' },
        { role: 'assistant' as const, content: '第 1 轮回复' },
      ],
      integrations: [{ integration_number: 1, usage: { total_tokens: 1 }, elapsed_ms: 1, tool_calls: 0, guidance: [] }],
      integration_traces: [{ integration_number: 1, reasoning: '思考 1', tools: [] }],
      pagination: { limit: 20, integration_count: 21, first_integration_number: 1, last_integration_number: 20, has_more_before: false, next_before: null },
    })

    const merged = mergeHistoryPages([latest, earlier])
    expect(merged?.messages.filter((message) => message.content).map((message) => message.content)).toEqual([
      '第 1 轮', '第 1 轮回复', '第 21 轮', '第 21 轮回复',
    ])
    expect(merged?.pagination).toMatchObject({ integration_count: 21, first_integration_number: 1, last_integration_number: 21, has_more_before: false })
    const items = buildHistoryItems(latest)
    expect(items[0]).toMatchObject({ id: 'history_card_s1_61_user', content: '第 21 轮' })
    expect(items[1]).toMatchObject({ id: 'history_reasoning_card_s1_62', content: '思考 21' })
    expect(items.at(-1)).toMatchObject({ id: 'history_usage_i_21', round: 21 })
  })

  it.each(['required', 'detached'])('迟到的 %s 回执在分页恢复后仍归原轮次统计', (mode) => {
    const history = cardHistory({
      messages: [
        { role: 'user', content: '启动旧任务' },
        { role: 'assistant', content: '旧任务交付' },
        { role: 'user', content: '处理新任务' },
        { role: 'assistant', content: '新任务交付' },
      ],
      integrations: [
        { integration_number: 1, usage: { input_tokens: 11 } },
        { integration_number: 2, usage: { input_tokens: 22 } },
      ],
    })
    const late: HistoryResponse['cards'][number] = {
      card_id: 'late-receipt', integration_id: 'i_1', seq: 5,
      raw_kind: 'tool_result', created_at: '2026-11-08T13:00:00Z',
      // Historical detached exits retain their RAW cursor, without a tool projection.
      ...(mode === 'required' ? { tool: {
        execution_id: 'late-job', call_id: 'old-call', name: 'shell', seq: 5,
        status: 'error', elapsed_ms: 0, arguments_text: '{}', arguments_truncated: false,
        result_text: '{"ok":false}', result_truncated: false,
      } } : {}),
    }
    history.integrations[0] = { ...history.integrations[0], last_seq: 5, initial_card: history.cards[0] }
    const latest = { ...history, cards: [...history.cards.slice(2), late] }
    const earlier = { ...history, cards: history.cards.slice(0, 2) }

    for (const page of [latest, mergeHistoryPages([latest, earlier])]) {
      const replies = groupConversationItems(buildHistoryItems(page))
        .filter((block) => block.kind === 'assistant')
      expect(replies.map((block) => partitionAssistantTurnItems(block.items).usageItems.map((item) => item.round)))
        .toEqual([[1], [2]])
      expect(replies.map((block) => block.items.filter((item) => item.kind === 'tool').map((item) => item.id)))
        .toEqual([mode === 'required' ? ['history_tool_late-job'] : [], []])
    }
  })

  it('长任务只加载末页时仍恢复原始提问，合并包含原始卡片的前页时不重复', () => {
    const initial: HistoryResponse['cards'][number] = {
      card_id: 'long-input', integration_id: 'long', seq: 3, raw_kind: 'user_text', raw_level: 'initial',
      created_at: '2026-11-04T00:00:00Z',
      message: { role: 'user', content: '长任务的原始提问', integration_number: 2 },
    }
    const latest = cardHistory({
      cards: [{ card_id: 'long-final', integration_id: 'long', seq: 426, raw_kind: 'agent_text',
        raw_level: 'final', created_at: '2026-11-04T01:00:00Z',
        message: { role: 'assistant', content: '最终结果' } }],
      integrations: [{ integration_id: 'long', integration_number: 2, last_seq: 426, initial_card: initial }],
      pagination: { first_seq: 426, last_seq: 426, next_before: 426, has_more_before: true },
    })
    const latestItems = buildHistoryItems(latest)
    expect(latestItems.filter((item) => item.kind === 'message')).toMatchObject([
      { id: 'history_long-input_user', role: 'user', content: '长任务的原始提问', integrationNumber: 2 },
      { role: 'assistant', content: '最终结果', level: 'final' },
    ])
    const earlier = cardHistory({ cards: [initial],
      integrations: latest.integrations, pagination: { first_seq: 3, last_seq: 3 } })
    const mergedItems = buildHistoryItems(mergeHistoryPages([latest, earlier]))
    expect(mergedItems.filter((item) => item.kind === 'message' && item.role === 'user')).toHaveLength(1)
    expect(groupConversationItems(mergedItems).at(-1)?.id).toBe(groupConversationItems(latestItems).at(-1)?.id)
  })

  it('加载更早轮次不会改变已显示智能体容器的标识', () => {
    const recent: ChatItem[] = [
      { id: 'recent-user', kind: 'message', role: 'user', content: '当前问题' },
      { id: 'recent-answer', kind: 'message', role: 'assistant', content: '当前回复' },
    ]
    const earlier: ChatItem[] = [
      { id: 'earlier-user', kind: 'message', role: 'user', content: '更早问题' },
      { id: 'earlier-answer', kind: 'message', role: 'assistant', content: '更早回复' },
    ]
    expect(groupConversationItems([...earlier, ...recent]).at(-1)?.id)
      .toBe(groupConversationItems(recent).at(-1)?.id)
  })

  it('done 结束流式标记，error 生成错误项', () => {
    let items: ChatItem[] = [{ id: 'a', kind: 'message', role: 'assistant', content: 'ok', streaming: true }]
    items = reduceRunEvent(items, { type: 'done' })
    expect(items[0]).toMatchObject({ streaming: false })
    items = reduceRunEvent(items, { type: 'error', error: { message: 'failed' } })
    expect(items.at(-1)).toMatchObject({ kind: 'error', content: 'failed' })
  })

  it.each([true, false])('待批准边界保留过程和未执行工具，不伪造最终正文（有临时正文：%s）', (withText) => {
    const planEvent = {
      type: 'tool_call_result' as const,
      tool_call_id: 'create-plan',
      tool_name: 'subagent_dispatch',
      result: {
        ok: true,
        result: {
          status: 'completed',
          agent: 'task_plan',
          data: { action: 'create' },
          plan: {
            plan_id: 'plan_12345678', title: '等待批准', description: '', status: 'pending',
            auto_accept: false, reminder: '', source: 'web', session_id: 'conversation-a',
            current_step: 'step_1', revision: 1, created_at: '', updated_at: '',
            steps: [{ step_id: 'step_1', title: '执行', description: '', status: 'pending', depends_on: [], critical: true }],
          },
        },
      },
      metadata: { status: 'completed' },
    }
    let items = reduceRunEvent([], planEvent)
    items = reduceRunEvent(items, {
      type: 'tool_call_result',
      tool_call_id: 'blocked-shell',
      tool_name: 'shell',
      result: { ok: false, error: { exception_type: 'TaskPlanCreationBoundary' } },
      metadata: { status: 'not_executed' },
    })
    if (withText) items = reduceRunEvent(items, { type: 'text_delta', content: '先检查这张计划。' })
    items = reduceRunEvent(items, {
      type: 'done',
      metadata: {
        committed: true,
        status: 'limited',
        stop_reason: 'task_plan_approval_required',
        awaiting_user_approval: true,
        plan_id: 'plan_12345678',
      },
    })

    expect(items.some((item) => item.kind === 'task_plan' && item.plan.plan_id === 'plan_12345678')).toBe(true)
    expect(items.find((item) => item.kind === 'tool' && item.callId === 'blocked-shell')).toMatchObject({ status: 'error' })
    expect(items.find((item) => item.kind === 'plan_creation')).toMatchObject({ planId: 'plan_12345678' })
    const message = items.find((item) => item.kind === 'message' && item.role === 'assistant')
    if (withText) expect(message).toMatchObject({ streaming: false, level: 'interim', content: '先检查这张计划。' })
    else expect(message).toBeUndefined()
  })

  it('紧急停止会固化部分正文并结束仍在运行的工具卡片', () => {
    const items = reduceRunEvent([
      { id: 'u1', kind: 'message', role: 'user', content: '开始执行' },
      { id: 't1', kind: 'tool', callId: 'call-1', name: 'shell', status: 'running' },
      { id: 'a1', kind: 'message', role: 'assistant', content: '部分结果', streaming: true },
    ], {
      type: 'done',
      metadata: {
        status: 'cancelled',
        cancelled: true,
        text: '部分结果\n\n[本轮已由用户紧急停止]',
      },
    })

    expect(items[1]).toMatchObject({ kind: 'tool', status: 'cancelled', result: { incomplete: true } })
    expect(items[2]).toMatchObject({
      kind: 'message',
      role: 'assistant',
      streaming: false,
      content: '部分结果\n\n[本轮已由用户紧急停止]',
    })
  })

  it('工具仍在停止时保留已收到的输出，回合收口不宣称已经退出', () => {
    const start: RunEvent = { type: 'tool_call_start', tool_call_id: 'shell-call', tool_name: 'shell' }
    const snapshot = { ok: false, incomplete: true, result: { output: '已收到的输出' } }
    const items = reduceRunEvent(reduceRunEvent([], start), {
      type: 'tool_call_result', tool_call_id: 'shell-call', result: snapshot,
      metadata: { status: 'cancelling', execution_live: true },
    })
    expect(items).toMatchObject([{ kind: 'tool', status: 'cancelling', result: snapshot }])

    const stopped = reduceRunEvent(items, {
      type: 'done',
      metadata: {
        status: 'cancelled', stop_reason: 'stop_exit_unconfirmed',
        unfinished_tasks: [{ tool_call_id: 'shell-call', execution_live: true }],
      },
    })
    expect(stopped.filter(item => item.kind === 'tool')).toMatchObject([
      { kind: 'tool', status: 'stop_exit_unconfirmed', result: snapshot },
    ])
  })

  it('工具循环受限会保留终止正文并结束尚未执行的工具卡片', () => {
    const items = reduceRunEvent([
      { id: 'u1', kind: 'message', role: 'user', content: '继续读取' },
      { id: 't1', kind: 'tool', callId: 'call-1', name: 'file', status: 'running' },
      { id: 'a1', kind: 'message', role: 'assistant', content: '读取中', streaming: true },
    ], {
      type: 'done',
      metadata: {
        committed: true,
        status: 'limited',
        stop_reason: 'max_tool_iterations',
        text: '读取中\n\n[本轮工具循环已达到最大次数 80，本轮已停止]',
      },
    })

    expect(items[1]).toMatchObject({
      kind: 'tool',
      status: 'error',
      result: { ok: false, error: { exception_type: 'ToolLoopLimitExceeded' } },
    })
    expect(items[2]).toMatchObject({
      kind: 'message',
      role: 'assistant',
      streaming: false,
      content: '读取中\n\n[本轮工具循环已达到最大次数 80，本轮已停止]',
    })
  })

  it('历史中的未执行和拦截工具按错误状态恢复', () => {
    const items = buildHistoryItems(cardHistory({
      user: 'kesepain', source: 'web', session_id: 'limited',
      messages: [
        { role: 'user', content: '开始' },
        { role: 'assistant', content: '[本轮工具循环已达到最大次数 80，本轮已停止]' },
      ],
      integrations: [{ integration_number: 1, usage: {}, elapsed_ms: 1, tool_calls: 2, guidance: [] }],
      integration_traces: [{ integration_number: 1, reasoning: '', tools: [
        { call_id: 'one', name: 'file', status: 'not_executed', elapsed_ms: 0, arguments_text: '{}', arguments_truncated: false, result_text: '{}', result_truncated: false, artifacts: [] },
        { call_id: 'two', name: 'file', status: 'identical_call_blocked', elapsed_ms: 0, arguments_text: '{}', arguments_truncated: false, result_text: '{}', result_truncated: false, artifacts: [] },
      ] }],
      pagination: { limit: 20, integration_count: 1, first_integration_number: 1, last_integration_number: 1, has_more_before: false, next_before: null },
    }))
    expect(items.filter((item) => item.kind === 'tool')).toEqual([
      expect.objectContaining({ callId: 'one', status: 'error' }),
      expect.objectContaining({ callId: 'two', status: 'error' }),
    ])
  })

  it('实时终态仅绑定本轮真实整合 ID，不把重试、重放或计划执行当成新输入', () => {
    const initial: ChatItem = { id: 'local', kind: 'message', role: 'user', content: '' }
    const terminal: RunEvent = { type: 'done', metadata: { committed: true, integration_id: 'saved-1', run_id: 'run-1' } }
    const first = reduceRunEvent([initial, { id: 'retry', kind: 'retry_boundary', attempt: 2, phase: 'active' }], terminal)
    expect(first[0]).toMatchObject({ id: 'local', integrationId: 'saved-1' })
    const second = [...first, { ...initial, id: 'local-2' }]
    expect(reduceRunEvent(second, terminal)).toBe(second)
    const plan = reduceRunEvent([initial, { id: 'plan', kind: 'execution_marker', planId: 'p' }], terminal)
    expect(plan[0]).not.toHaveProperty('integrationId')
    expect(reduceRunEvent([initial], { type: 'done', metadata: { committed: false, integration_id: 'ignored' } })[0])
      .not.toHaveProperty('integrationId')
  })

  it('done 生成可持久化的逐轮统计卡片', () => {
    const items = reduceRunEvent([], { type: 'done', usage: { prompt_tokens: 10, completion_tokens: 2, total_tokens: 12, provider_request_count: 2 }, metadata: { elapsed_ms: 35, tool_calls: 1 } })
    expect(items[0]).toMatchObject({ kind: 'usage', elapsedMs: 35, toolCalls: 1, providerRequestCount: 2, usage: { total_tokens: 12 } })
  })

  it.each([undefined, 'integration_one'])('重复终态不会重复统计或再次修改正文（轮次 ID：%s）', (integrationId) => {
    const terminal: RunEvent = {
      type: 'done', usage: { total_tokens: 12 },
      metadata: { integration_id: integrationId, status: 'completed', text: '最终回复' },
    }
    const once = reduceRunEvent([
      { id: 'user', kind: 'message', role: 'user', content: '开始' },
      { id: 'answer', kind: 'message', role: 'assistant', content: '最终回复', streaming: true },
    ], terminal)
    expect(reduceRunEvent(once, terminal)).toBe(once)
    expect(once.filter(item => item.kind === 'usage')).toHaveLength(1)
  })

  it('旧轮次终态在下一轮到达后重放，不会结束新正文或重复旧统计', () => {
    const terminal: RunEvent = {
      type: 'done', usage: { total_tokens: 12 },
      metadata: { integration_id: 'integration_old', status: 'completed', text: '旧回复' },
    }
    const previous = reduceRunEvent([], terminal)
    const current: ChatItem[] = [
      ...previous,
      { id: 'next-user', kind: 'message', role: 'user', content: '继续' },
      { id: 'next-answer', kind: 'message', role: 'assistant', content: '新回复', streaming: true },
    ]
    expect(reduceRunEvent(current, terminal)).toBe(current)
    const finished = reduceRunEvent(current, {
      type: 'done', usage: terminal.usage,
      metadata: { integration_id: 'integration_new', status: 'completed', text: '新回复' },
    })
    expect(finished.filter(item => item.kind === 'usage')).toMatchObject([
      { integrationId: 'integration_old', usage: { total_tokens: 12 } },
      { integrationId: 'integration_new', usage: { total_tokens: 12 } },
    ])
  })

  it('恢复时按执行身份原位合并，不吞掉同调用编号的其他轮次或同轮后台回执', () => {
    const prior: ChatItem = { id: 'old', kind: 'tool', name: 'file', executionId: 'previous', callId: 'same', status: 'success' }
    const pending: ChatItem = { ...prior, id: 'pending', executionId: 'current', status: 'running',
      argumentsText: '{"path":"kept"}', resultText: '', historyDetail: { integrationId: 'new', seq: 7 } }
    const sibling: ChatItem = { ...prior, id: 'sibling', executionId: 'background' }
    const event: RunEvent = { type: 'tool_call_result', tool_name: 'file', tool_call_id: 'same',
      metadata: { execution_id: 'current' }, result: { ok: true } }
    const merged = mergeHistoryAndLiveItems([prior, pending, sibling], reduceRunEvent([], event))
    expect(merged.map(item => item.id)).toEqual(['old', 'pending', 'sibling'])
    expect(merged[1]).toMatchObject({ status: 'success', argumentsText: pending.argumentsText, result: event.result })
    expect(merged[1]).not.toHaveProperty('historyDetail')
    expect(merged[1]).not.toHaveProperty('resultText')
  })

  it('恢复态旧统计与历史交接时只保留持久统计，不误删下一轮的同值统计或工具', () => {
    const history = cardHistory({
      messages: [
        { role: 'user', content: '上一轮' },
        { role: 'assistant', content: '上一轮回复' },
      ],
      integrations: [{ integration_number: 1, usage: { total_tokens: 12 }, elapsed_ms: 100 }],
      integration_traces: [{ integration_number: 1, tools: [{ call_id: 'old-tool', name: 'file' }] }],
    })
    const saved = buildHistoryItems(history)
    const oldTerminal: RunEvent = {
      type: 'done', usage: { total_tokens: 12 },
      metadata: { integration_id: 'i_1', elapsed_ms: 0 },
    }
    let live = prepareRunUserMessage(reduceRunEvent([], oldTerminal), {
      id: 'next-user', kind: 'message', role: 'user', content: '下一轮', integrationNumber: 2,
    }, true)
    live = reduceRunEvent(live, { type: 'tool_call_start', tool_call_id: 'new-tool', tool_name: 'shell' })
    live = reduceRunEvent(live, { type: 'tool_call_result', tool_call_id: 'new-tool', result: { ok: true } })
    live = reduceRunEvent(live, {
      type: 'done', usage: { total_tokens: 12 },
      metadata: { integration_id: 'i_2', status: 'completed', text: '下一轮回复' },
    })
    const merged = mergeHistoryAndLiveItems(saved, live)
    expect(merged.filter(item => item.kind === 'usage')).toMatchObject([
      { id: 'history_usage_i_1', integrationId: 'i_1', elapsedMs: 100 },
      { id: 'usage_i_2', integrationId: 'i_2', usage: { total_tokens: 12 } },
    ])
    const replies = groupConversationItems(merged).filter(block => block.kind === 'assistant')
    expect(replies.map(block => partitionAssistantTurnItems(block.items).usageItems.length)).toEqual([1, 1])
    expect(merged.filter(item => item.kind === 'tool').map(item => item.callId)).toEqual(['old-tool', 'new-tool'])
  })

  it('媒体事件生成稳定产物卡片并按资产与路径去重', () => {
    const event = {
      type: 'media_output' as const,
      result: {
        asset_id: 'asset_output_1', type: 'audio', name: 'answer.mp3',
        scope: 'download', path: 'answer.mp3', mime_type: 'audio/mpeg',
        size: 128, checksum_sha256: 'a'.repeat(64),
      },
    }
    const once = reduceRunEvent([], event)
    const twice = reduceRunEvent(once, event)
    expect(once[0]).toMatchObject({ kind: 'media', artifact: { path: 'answer.mp3', type: 'audio' } })
    expect(twice).toHaveLength(1)
  })

  it('媒体卡片使用校验和路由并保留嵌套路径作为快速定位提示', () => {
    const artifact: MediaArtifact = {
      asset_id: 'asset_output_2',
      type: 'image',
      name: 'generated.png',
      scope: 'download',
      path: 'projects/report/generated.png',
      mime_type: 'image/png',
      size: 1137,
      checksum_sha256: 'b'.repeat(64),
    }

    expect(mediaArtifactUrl('test user', artifact)).toBe(
      `/api/users/test%20user/artifacts/${'b'.repeat(64)}?path=projects%2Freport%2Fgenerated.png&size=1137`,
    )
  })
})
