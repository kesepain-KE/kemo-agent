import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { http, HttpResponse } from 'msw'
import type { TodoBoard } from '../api/todo'
import type { ChatItem, HistoryResponse, PlanSummary } from '../types/api'
import { cardHistory } from '../test/cardHistory'
import { server } from '../test/server'
import { AssistantTurn, assistantTurnPropsEqual } from './ChatPageView'
import { ChatStreamFixture, createChatStreamItems } from '../test/chatStreamFixture'
import { stripBackendJudgmentAsides } from './assistantOutput'
import { buildHistoryItems, reduceRunEvent, resetCurrentRoundItemsForRetry } from './chatState'

const probes = vi.hoisted(() => ({ partition: vi.fn(), copy: vi.fn() }))
vi.mock('./chatState', async (importOriginal) => {
  const original = await importOriginal<typeof import('./chatState')>()
  return { ...original, partitionAssistantTurnItems: (...args: Parameters<typeof original.partitionAssistantTurnItems>) => {
    probes.partition()
    return original.partitionAssistantTurnItems(...args)
  } }
})
vi.mock('../components/Chat/inlineWidgetProtocol', async (importOriginal) => {
  const original = await importOriginal<typeof import('../components/Chat/inlineWidgetProtocol')>()
  return { ...original, copyableAssistantText: (source: string) => {
    probes.copy(source)
    return original.copyableAssistantText(source)
  } }
})

function toolItem(id: string): Extract<ChatItem, { kind: 'tool' }> {
  return {
    id,
    kind: 'tool',
    callId: id,
    name: 'file',
    status: 'success',
    arguments: {},
    result: { ok: true },
  }
}

function todoBoard(id: string, finished = false): TodoBoard {
  return {
    integration_id: id, run_id: `run_${id}`, goal: `目标 ${id}`, goal_revision: 1,
    revision: 2, mode: 'assisted', needs_review: false, finished, waiting_for_guidance: false,
    run_status: finished ? 'completed' : 'running', end_reason: null, gate_reason: null,
    items: [{ id: 'check', title: `步骤 ${id}`, status: 'completed', required: true,
      reason: '', verification: 'unverified', evidence: [] }],
  }
}

describe('ChatPageView streaming render boundaries', () => {
  beforeEach(() => vi.clearAllMocks())

  it('shows only the current heartbeat as live progress, not assistant text', () => {
    let items = createChatStreamItems(0)
    function heartbeat(elapsed: number) {
      items = reduceRunEvent(items, {
        type: 'subagent_progress', tool_call_id: 'call-worker',
        metadata: { task_id: 'task-worker', status: 'running', heartbeat: true,
          elapsed_seconds: elapsed, recent_cards: [{ summary: '内部卡片不展示' }] },
      })
    }
    heartbeat(600)
    const view = render(<ChatStreamFixture items={items} />)
    const progress = screen.getByText('子代理已运行 10 分钟，仍在执行')
    expect(progress).toHaveAttribute('role', 'status')
    expect(progress.closest('article')).toBeNull()
    expect(screen.queryByText('内部卡片不展示')).not.toBeInTheDocument()
    heartbeat(1200)
    view.rerender(<ChatStreamFixture items={items} />)
    expect(screen.queryByText('子代理已运行 10 分钟，仍在执行')).not.toBeInTheDocument()
    expect(screen.getAllByText('子代理已运行 20 分钟，仍在执行')).toHaveLength(1)
    items = reduceRunEvent(items, { type: 'done' })
    view.rerender(<ChatStreamFixture items={items} />)
    expect(screen.queryByText('子代理已运行 20 分钟，仍在执行')).not.toBeInTheDocument()
  })

  it('compares an unchanged turn and detects content and callback changes', () => {
    const items = Array.from({ length: 800 }, (_, index) => toolItem(`tool-${index}`))
    const callbacks = {
      resolvePlan: vi.fn((plan: PlanSummary) => plan),
      revealPlan: vi.fn(),
      regenerateLastResponse: vi.fn(),
      copyMessage: vi.fn(),
      handleWidgetAction: vi.fn(),
    }
    const previous = {
      block: { id: 'turn-1', kind: 'assistant' as const, items },
      user: 'alice',
      sessionId: 'session-1',
      running: true,
      conversationBusy: '',
      lastUserMessage: undefined,
      copiedItem: '',
      ...callbacks,
    }
    const next = { ...previous, block: { ...previous.block, items: [...items] } }
    expect(assistantTurnPropsEqual(previous, next)).toBe(true)
    expect(assistantTurnPropsEqual(previous, { ...next, copyMessage: vi.fn() })).toBe(false)

    const changed = {
      ...next,
      block: {
        ...next.block,
        items: [...items.slice(0, -1), toolItem('tool-last-changed')],
      },
    }
    expect(assistantTurnPropsEqual(previous, changed)).toBe(false)
  })

  it('skips the unchanged assistant turn when an unrelated page state updates', () => {
    const item = toolItem('tool-1')
    const callbacks = {
      resolvePlan: vi.fn((plan: PlanSummary) => plan),
      revealPlan: vi.fn(),
      regenerateLastResponse: vi.fn(),
      copyMessage: vi.fn(),
      handleWidgetAction: vi.fn(),
    }
    const props = {
      block: { id: 'turn-1', kind: 'assistant' as const, items: [item] },
      user: 'alice',
      sessionId: 'session-1',
      running: true,
      conversationBusy: '',
      lastUserMessage: undefined,
      copiedItem: '',
      ...callbacks,
    }
    function Harness({ tick }: { tick: number }) {
      return (
        <div data-tick={tick}>
          <AssistantTurn {...props} block={{ ...props.block, items: [...props.block.items] }} />
        </div>
      )
    }

    const view = render(<Harness tick={0} />)
    const partitionCalls = probes.partition.mock.calls.length
    view.rerender(<Harness tick={1} />)

    expect(probes.partition).toHaveBeenCalledTimes(partitionCalls)
    expect(view.container.querySelector('.tool-call')).not.toBeNull()
  })

  it('keeps the entire historical DOM and expanded tool state across real page deltas', async () => {
    let items = createChatStreamItems()
    const view = render(<ChatStreamFixture items={items} reveal />)
    await waitFor(() => expect(view.container.querySelectorAll('.markdown-body')).toHaveLength(21))
    expect(view.container.querySelector('.stream-text-reveal')).not.toBeNull()
    const articles = Array.from(view.container.querySelectorAll('.msg.is-assistant'))
    fireEvent.click(within(articles[0] as HTMLElement).getByRole('button', { name: '展开处理过程' }))
    const firstTool = articles[0].querySelector<HTMLButtonElement>('.tool-call-head')!
    fireEvent.click(firstTool)
    expect(firstTool).toHaveAttribute('aria-expanded', 'true')
    const historicalArticles = articles.slice(0, -1)
    const historicalNodes = historicalArticles.map((article) => Array.from(article.querySelectorAll('*')))
    const partitionCalls = probes.partition.mock.calls.length
    const mutations: MutationRecord[] = []
    const observer = new MutationObserver((records) => mutations.push(...records))
    for (const article of historicalArticles) {
      observer.observe(article, { attributes: true, childList: true, characterData: true, subtree: true })
    }
    for (let index = 0; index < 10; index += 1) {
      items = items.map((item) => item.id === 'answer-live' && item.kind === 'message'
        ? { ...item, content: `${item.content}，增量 ${index}` } : item)
      view.rerender(<ChatStreamFixture items={items} tick={index} reveal />)
    }
    await Promise.resolve()
    observer.disconnect()
    expect(probes.partition).toHaveBeenCalledTimes(partitionCalls + 10)
    expect(probes.copy).not.toHaveBeenCalled()
    historicalArticles.forEach((article, index) => {
      expect(Array.from(article.querySelectorAll('*'))).toEqual(historicalNodes[index])
    })
    expect(mutations).toHaveLength(0)
    expect(firstTool).toHaveAttribute('aria-expanded', 'true')
    expect(view.container.querySelector('.composer-dock')).not.toBeNull()
    expect(view.container.querySelector('.user-message-navigator')).toBeDefined()
    expect(view.container.querySelectorAll('.markdown-body')[20]).toHaveTextContent('增量 9')
  })

  it('keeps measured React render calls below 50ms during 10 full conversation-delta renders', async () => {
    let items = createChatStreamItems()
    const view = render(<ChatStreamFixture items={items} reveal />)
    await waitFor(() => expect(view.container.querySelectorAll('.markdown-body')).toHaveLength(21))
    const samples: number[] = []
    for (let index = 0; index < 10; index += 1) {
      items = items.map((item) => item.id === 'answer-live' && item.kind === 'message'
        ? { ...item, content: `${item.content}，计时 ${index}` } : item)
      const started = performance.now()
      view.rerender(<ChatStreamFixture items={items} tick={index} reveal />)
      samples.push(performance.now() - started)
    }
    expect(Math.max(...samples)).toBeLessThan(50)
  })

  it('keeps the historical turn and its expanded tool DOM when earlier turns are prepended', async () => {
    const recent = createChatStreamItems(1)
    const view = render(<ChatStreamFixture items={recent} />)
    await waitFor(() => expect(view.container.querySelectorAll('.markdown-body')).toHaveLength(2))
    const body = view.container.querySelector('.msg.is-assistant > .msg-body')!
    const toggle = screen.getByRole('button', { name: '展开处理过程' })
    fireEvent.click(toggle)
    const tool = body.querySelector<HTMLButtonElement>('.tool-call-head')!
    expect(tool).toBeVisible()
    fireEvent.click(tool)
    expect(tool).toHaveAttribute('aria-expanded', 'true')
    const earlier: ChatItem[] = [
      { id: 'older-user', kind: 'message', role: 'user', content: '分页补入的提问' },
      { id: 'older-answer', kind: 'message', role: 'assistant', content: '分页补入的回复', level: 'final' },
    ]
    view.rerender(<ChatStreamFixture items={[...earlier, ...recent]} />)
    expect(body).toBeInTheDocument()
    expect(body.querySelector('.tool-call-head')).toBe(tool)
    expect(tool).toHaveAttribute('aria-expanded', 'true')
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
  })

  it('keeps completed steps docked until the run actually ends and only reads the clicked history', async () => {
    const reads: string[] = []
    server.use(http.get('/api/users/alice/sessions/offline-stream-fixture/todo', ({ request }) => {
      const params = new URL(request.url).searchParams
      const id = params.get('integration_id')!
      reads.push(`${params.get('source')}:${id}`)
      return HttpResponse.json({ board: todoBoard(id, true) })
    }))
    const recent = buildHistoryItems(cardHistory({
      messages: [{ role: 'user', content: '普通问题' }, { role: 'assistant', content: '没有清单的正文' }],
      integrations: [{ integration_number: 1 }],
    }))
    const live: ChatItem[] = [
      { id: 'user-live', kind: 'message', role: 'user', content: '带清单的问题' },
      { id: 'reply-live', kind: 'message', role: 'assistant', content: '当前回复', streaming: true },
    ]
    const view = render(<ChatStreamFixture items={[...recent, ...live]} todoBoard={todoBoard('current')} />)
    const dock = screen.getByRole('region', { name: '对话任务侧栏' })
    expect(within(dock).getByText('1/1')).toBeVisible()
    const stream = view.container.querySelector('.chat-scroll')
    const composer = view.container.querySelector('.composer-dock')

    const terminal: ChatItem[] = [
      live[0], { ...live[1] as Extract<ChatItem, { kind: 'message' }>, streaming: false, level: 'final' },
      { id: 'usage-current', kind: 'usage', integrationId: 'current', usage: {} },
    ]
    view.rerender(<ChatStreamFixture items={[...recent, ...terminal]} todoBoard={todoBoard('current', true)} />)
    expect(dock).not.toBeInTheDocument()
    expect(view.container.querySelector('.chat-scroll')).toBe(stream)
    expect(view.container.querySelector('.composer-dock')).toBe(composer)
    expect(reads).toEqual([])
    const current = view.container.querySelectorAll<HTMLElement>('.msg.is-assistant')[1]
    fireEvent.click(within(current).getByRole('button', { name: '展开处理过程' }))
    expect(await within(current).findByText('步骤 current')).toBeVisible()
    expect(current.querySelector('.msg-body')?.lastElementChild).toHaveClass('assistant-turn-extras')
    fireEvent.click(within(current).getByRole('button', { name: '折叠处理过程' }))
    expect(within(current).queryByRole('region', { name: 'Todo 清单' })).toBeNull()

    const earlier = buildHistoryItems(cardHistory({
      session_id: 'older',
      messages: [{ role: 'user', content: '早期提问', integration_id: 'earlier' },
        { role: 'assistant', content: '准备检查', integration_id: 'earlier', level: 'interim' },
        { role: 'assistant', content: '中断前留下的正文', integration_id: 'earlier', level: 'interim' },
        { role: 'assistant', content: ' ', reasoning: '后续思考', integration_id: 'earlier', level: 'interim' }],
      integrations: [{ integration_id: 'earlier', status: 'limited', has_todo: true }],
    }))
    view.rerender(<ChatStreamFixture items={[...earlier, ...recent, ...terminal]} />)
    const old = within(view.container.querySelector<HTMLElement>('.msg.is-assistant')!)
    expect(old.getByRole('status')).toHaveTextContent('受限结束 · 助手临时正文')
    expect(old.getByText('中断前留下的正文')).toBeVisible()
    expect(old.getByText('准备检查')).not.toBeVisible()
    expect(old.queryByRole('button', { name: '复制智能体回复' })).toBeNull()
    fireEvent.click(old.getByRole('button', { name: '展开处理过程' }))
    expect(old.getByText('准备检查')).toBeVisible()
    expect(old.getByText('中断前留下的正文')).toBeVisible()
    expect(await old.findByText('步骤 earlier')).toBeVisible()
    expect(old.queryByText('步骤 current')).toBeNull()
    fireEvent.click(old.getByRole('button', { name: '折叠处理过程' }))
    expect(old.getByText('中断前留下的正文')).toBeVisible()
    expect(reads).toEqual(['web:current', 'web:earlier'])
  })

  it.each([['limited', '受限结束'], ['partial', '部分完成']])(
    'keeps the latest interim message visible on a live %s Todo stop without making it final', async (status, label) => {
      const user: ChatItem = { id: 'user-live', kind: 'message', role: 'user', content: '检查更新' }
      const note: ChatItem = { id: 'note', kind: 'message', role: 'assistant', content: '准备检查更新', level: 'interim' }
      const items = reduceRunEvent([user, note, toolItem('last-tool')], {
        type: 'text_delta', content: '安装包已核对，更新尚未完成。',
      })
      const view = render(<ChatStreamFixture items={items} todoBoard={todoBoard('stopped')} />)
      expect(await screen.findByText('安装包已核对，更新尚未完成。')).toBeVisible()
      const terminal = reduceRunEvent(items, {
        type: 'done', metadata: { status, integration_id: 'stopped',
          todo_gate_reason: 'todo_ended', text: 'Todo 提前结束：需要确认环境', usage: { total_tokens: 12 } },
        usage: status === 'limited' ? { total_tokens: 12 } : undefined,
      })
      view.rerender(<ChatStreamFixture items={terminal} todoBoard={{ ...todoBoard('stopped', true), run_status: status }} />)
      const turn = view.container.querySelector<HTMLElement>('article.msg.is-assistant')!
      expect(within(turn).getByRole('status')).toHaveTextContent(label + ' · 助手临时正文')
      expect(within(turn).getByText('安装包已核对，更新尚未完成。')).toBeVisible()
      expect(within(turn).getByText('准备检查更新')).not.toBeVisible()
      expect(within(turn).queryByRole('button', { name: '复制智能体回复' })).toBeNull()
      expect(screen.queryByRole('button', { name: /file/ })).not.toBeInTheDocument()
      expect(screen.queryByRole('region', { name: '对话任务侧栏' })).not.toBeInTheDocument()
      expect(terminal).not.toContainEqual(expect.objectContaining({ level: 'final' }))
    },
  )

  it.each(['live', 'history'])('moves %s media below final text inside the avatar fold', async (source) => {
    const artifact = { asset_id: 'asset-photo', path: 'photo.png', name: 'photo.png', type: 'image' as const,
      scope: 'download' as const, mime_type: 'image/png', size: 12, checksum_sha256: '' }
    const history = cardHistory({
      messages: [{ role: 'user', content: '检查媒体' }, { role: 'assistant', content: '最终正文' }],
      integrations: [{ integration_number: 1 }],
      integration_traces: [{ integration_number: 1, tools: [
        { call_id: 'tool-image', name: 'file', artifacts: [artifact] },
      ] }],
    })
    const user: ChatItem = { id: 'user-live', kind: 'message', role: 'user', content: '检查媒体' }
    const interim = reduceRunEvent([user], { type: 'media_output', result: artifact })
    const view = render(<ChatStreamFixture items={interim} />)
    expect(screen.getByRole('img', { name: 'photo.png' })).toBeVisible()
    const items = source === 'history' ? buildHistoryItems(history) : reduceRunEvent(interim, {
      type: 'done', metadata: { status: 'completed', integration_id: 'media-round', text: '最终正文' }, usage: {},
    })
    view.rerender(<ChatStreamFixture items={items} />)
    const reply = await screen.findByText('最终正文')
    expect(screen.queryByRole('img', { name: 'photo.png' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '展开处理过程' }))
    const photo = screen.getByRole('img', { name: 'photo.png' })
    expect(photo.closest('.assistant-turn-extras')).not.toBeNull()
    expect(reply.compareDocumentPosition(photo) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '折叠处理过程' }))
    expect(screen.queryByRole('img', { name: 'photo.png' })).toBeNull()
    expect(screen.getByText('最终正文')).toBeVisible()
  })

  it('copies the latest full reply on demand and uses the latest callback', () => {
    const copyMessage = vi.fn()
    const nextCopyMessage = vi.fn()
    const props = {
      block: { id: 'turn-copy', kind: 'assistant' as const, items: [
        { id: 'copy-answer', kind: 'message' as const, role: 'assistant' as const, content: '旧正文', level: 'final' as const },
      ] },
      user: 'alice', sessionId: 'session-1', running: false, conversationBusy: '',
      lastUserMessage: undefined, copiedItem: '', copyMessage,
      resolvePlan: (plan: PlanSummary) => plan,
      revealPlan: vi.fn(), regenerateLastResponse: vi.fn(), handleWidgetAction: vi.fn(),
    }
    const view = render(<AssistantTurn {...props} />)
    const nextProps = { ...props, copyMessage: nextCopyMessage, block: {
      ...props.block, items: [{ ...props.block.items[0], content: '最新正文' }],
    } }
    view.rerender(<AssistantTurn {...nextProps} />)
    expect(probes.copy).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: '复制智能体回复' }))
    expect(probes.copy).toHaveBeenCalledWith('最新正文')
    expect(nextCopyMessage).toHaveBeenCalledWith('copy-answer', '最新正文')
    expect(copyMessage).not.toHaveBeenCalled()
  })

  it('hides backend duplicate-call asides from the final reply and copied text', () => {
    const copyMessage = vi.fn()
    const aside = '（第二次调用被系统判定为重复调用已拦截，时间以上面这次实测结果为准。）'
    const content = `时区偏移：+0800（Asia/Shanghai）\n${aside}`
    const props = {
      block: { id: 'turn-backend-aside', kind: 'assistant' as const, items: [
        { id: 'answer-backend-aside', kind: 'message' as const, role: 'assistant' as const, content, level: 'final' as const },
      ] },
      user: 'alice', sessionId: 'session-1', running: false, conversationBusy: '',
      lastUserMessage: undefined, copiedItem: '', copyMessage,
      resolvePlan: (plan: PlanSummary) => plan,
      revealPlan: vi.fn(), regenerateLastResponse: vi.fn(), handleWidgetAction: vi.fn(),
    }
    const view = render(<AssistantTurn {...props} />)
    expect(view.container.textContent).toContain('Asia/Shanghai')
    expect(view.container.textContent).not.toContain('第二次调用')
    fireEvent.click(screen.getByRole('button', { name: '复制智能体回复' }))
    expect(copyMessage).toHaveBeenCalledWith('answer-backend-aside', stripBackendJudgmentAsides(content))
  })

  it('copies only the confirmed reply after a retry, with widget text instead of its JSON', () => {
    const copyMessage = vi.fn()
    const user: ChatItem = { id: 'retry-question', kind: 'message', role: 'user', content: '核对结果' }
    const show = (items: ChatItem[], running: boolean) => <AssistantTurn
      block={{ id: 'retry-turn', kind: 'assistant', items }}
      user="alice" sessionId="session-1" running={running} conversationBusy=""
      lastUserMessage={user} copiedItem="" copyMessage={copyMessage}
      resolvePlan={plan => plan} revealPlan={vi.fn()} regenerateLastResponse={vi.fn()} handleWidgetAction={vi.fn()} />
    let items = reduceRunEvent([user], { type: 'text_delta', content: '重试前的草稿', response_id: 'r1', item_id: 'draft' })
    items = resetCurrentRoundItemsForRetry(items)
    items = reduceRunEvent(items, { type: 'text_delta', content: '重试中的临时正文', response_id: 'r2', item_id: 'interim' })
    items = reduceRunEvent(items, { type: 'text_delta', content: '生成中的结果', response_id: 'r3', item_id: 'answer' })
    const view = render(show(items, true))
    expect(screen.getByText('重试前的草稿')).toBeVisible()
    expect(screen.queryByRole('button', { name: '复制智能体回复' })).not.toBeInTheDocument()

    const finalText = '已核对。\n\n```kemo-widget\n' + JSON.stringify({
      schema_version: 1, id: 'check', component: 'callout', props: { content: '核对通过' }, fallback_text: '核对结果：通过。',
    }) + '\n```'
    const completed = reduceRunEvent(items, {
      type: 'done', metadata: { status: 'completed', text: finalText, final_item_ids: ['answer'] },
    })
    view.rerender(show(completed, false))
    expect(probes.copy).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: '复制智能体回复' }))
    expect(probes.copy.mock.calls).toEqual([[finalText]])
    expect(copyMessage.mock.calls).toEqual([[expect.any(String), '已核对。\n\n核对结果：通过。']])
  })

  it.each([
    ['思 工 文 思 工 文', ['思1', '工2', '文3', '思4', '工5', '文6']],
    ['思 文 思 文', ['思1', '文2', '思3', '文4']],
    ['思 工', ['思1', '工2']],
    ['工 文 思 工 文', ['工1', '文2', '思3', '工4', '文5']],
    ['文 思 工 文', ['文1', '思2', '工3', '文4']],
    ['思 工 思 工 文 思', ['思1\n\n思3', '工2', '工4', '文5', '思6']],
    ['思 空 工 思', ['思1\n\n思4', '工3']],
  ])('按可见正文分思考气泡：%s', (sequence, expected) => {
    let items: ChatItem[] = [{ id: 'user-live', kind: 'message', role: 'user', content: '试运行' }]
    for (const [i, kind] of sequence.split(' ').entries()) {
      const n = i + 1
      if (kind === '思') {
        items = reduceRunEvent(items, { type: 'reasoning_delta', content: `${kind}${n}`,
          request_id: `request-${n}`, response_id: `response-${n}`, item_id: 'reasoning' })
      } else if (kind === '工') {
        items = reduceRunEvent(items, { type: 'tool_call_start', tool_call_id: `call-${n}`, tool_name: `${kind}${n}` })
        items = reduceRunEvent(items, { type: 'tool_call_result', tool_call_id: `call-${n}`, result: { ok: true } })
      } else {
        items = reduceRunEvent(items, { type: 'text_delta', content: kind === '空' ? ' \t' : `${kind}${n}`,
          response_id: `text-${n}`, item_id: 'message' })
      }
    }

    const view = render(<ChatStreamFixture items={items} />)
    const cards = view.container.querySelectorAll('.msg.is-assistant :is(.trace, .tool-call, .assistant-response)')
    expect(Array.from(cards, (card) => (card.querySelector('pre, strong, .bubble') || card).textContent)).toEqual(expected)
    expect(screen.queryByRole('button', { name: '展开处理过程' })).not.toBeInTheDocument()
  })

  it('工具出现即结束思考的动效，合并后的思考只对新段做动效，正文到来时收起', () => {
    const first = '先定位需要检查的项目'
    const second = '再核对工具返回的内容'
    let items = reduceRunEvent([], { type: 'reasoning_delta', content: first, response_id: 'resp-1', item_id: 'reason' })
    const view = render(<ChatStreamFixture items={items} reveal />)
    const pre = view.container.querySelector('.trace pre')!
    expect(pre.querySelector('.stream-text-reveal')).not.toBeNull()

    items = reduceRunEvent(items, { type: 'tool_call_start', tool_call_id: 'read-1', tool_name: 'file' })
    view.rerender(<ChatStreamFixture items={items} reveal />)
    expect(screen.getByRole('button', { name: /file/ })).toBeVisible()
    expect(screen.getByRole('button', { name: '正在思考' })).toHaveAttribute('aria-expanded', 'true')
    expect(pre.textContent).toBe(first)
    expect(pre.querySelector('.stream-text-reveal')).toBeNull()
    const batched = render(<ChatStreamFixture items={items} reveal />)
    expect(batched.container.querySelector('.trace pre')?.textContent).toBe(first)
    expect(batched.container.querySelector('.trace .stream-text-reveal')).toBeNull()
    batched.unmount()

    items = reduceRunEvent(items, { type: 'reasoning_delta', content: second, response_id: 'resp-2', item_id: 'reason' })
    view.rerender(<ChatStreamFixture items={items} reveal />)
    expect(view.container.querySelectorAll('.trace')).toHaveLength(1)
    expect(view.container.querySelector('.trace pre')).toBe(pre)
    expect(pre.textContent).toBe(first + '\n\n' + second)
    expect(Array.from(pre.querySelectorAll('.stream-text-reveal'), node => node.textContent).join('')).toBe(second)

    const answer = '这里是正文。'
    items = reduceRunEvent(items, { type: 'text_delta', content: answer, response_id: 'resp-2', item_id: 'reply' })
    view.rerender(<ChatStreamFixture items={items} reveal />)
    expect(view.container.querySelector('.assistant-response')).toHaveTextContent(answer)
    expect(screen.getByRole('button', { name: '思考过程' })).toHaveAttribute('aria-expanded', 'false')
    expect(pre.querySelector('.stream-text-reveal')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '思考过程' }))
    expect(pre.textContent).toBe(first + '\n\n' + second)
    expect(pre.querySelector('.stream-text-reveal')).toBeNull()
  })

  it('流式最终正文出现时保留过程，收到 completed 后由头像收起', () => {
    const events = [
      { type: 'reasoning_delta', content: '本轮分析' },
      { type: 'text_delta', content: '我先检查', response_id: 'resp-1', item_id: 'interim' },
      { type: 'tool_call_start', tool_call_id: 'read-1', tool_name: 'file' },
      { type: 'tool_call_result', tool_call_id: 'read-1', result: { ok: true } },
      { type: 'text_delta', content: '检查完成', response_id: 'resp-2', item_id: 'final' },
    ] as const
    const items = events.reduce<ChatItem[]>(reduceRunEvent, [
      { id: 'user-live', kind: 'message', role: 'user', content: '检查一下' },
    ])
    const view = render(<ChatStreamFixture items={items} />)
    expect(screen.getByText('我先检查')).toBeVisible()
    const tool = screen.getByRole('button', { name: /file/ })
    fireEvent.click(tool)
    expect(tool).toHaveAttribute('aria-expanded', 'true')
    const paragraphs = view.container.querySelectorAll('.markdown-body')
    expect(paragraphs[paragraphs.length - 1]).toHaveTextContent('检查完成')
    expect(paragraphs[paragraphs.length - 1]).toBeVisible()
    expect(screen.queryByRole('button', { name: '展开处理过程' })).not.toBeInTheDocument()

    const completed = reduceRunEvent(items, { type: 'done',
      metadata: { status: 'completed', text: '检查完成', final_item_ids: ['final'] }, usage: { total_tokens: 12 } })
    view.rerender(<ChatStreamFixture items={completed} />)
    const toggle = screen.getByRole('button', { name: '展开处理过程' })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(screen.getByText('我先检查')).not.toBeVisible()
    expect(screen.getByText('本轮分析').closest('.trace')!).not.toBeVisible()
    expect(tool).not.toBeVisible()
    expect(screen.getByText('检查完成')).toBeVisible()
    expect(view.container.querySelector('.assistant-turn-footer .usage-card')).toBeVisible()
    fireEvent.click(toggle)
    expect(screen.getByText('我先检查')).toBeVisible()
    expect(screen.getByRole('button', { name: /file/ })).toBe(tool)
    expect(tool).toHaveAttribute('aria-expanded', 'true')
  })

  it('只有引导和最终正文时也能展开，未结束的引导不进入过程区', () => {
    const items: ChatItem[] = [
      { id: 'question', kind: 'message', role: 'user', content: '查一下' },
      { id: 'guide-only', kind: 'guidance', guidanceId: 'guide-only', content: '补充检查条件', status: 'accepted' },
      { id: 'answer', kind: 'message', role: 'assistant', content: '已经查完', providerItemId: 'final', streaming: true },
    ]
    const view = render(<ChatStreamFixture items={items} />)
    expect(screen.queryByText('补充检查条件')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '展开处理过程' })).not.toBeInTheDocument()

    const completed = reduceRunEvent(items, { type: 'done',
      metadata: { status: 'completed', text: '已经查完', final_item_ids: ['final'] } })
    view.rerender(<ChatStreamFixture items={completed} />)
    const toggle = screen.getByRole('button', { name: '展开处理过程' })
    const guidance = screen.getByText('补充检查条件')
    expect(guidance).not.toBeVisible()
    expect(screen.getByText('已经查完')).toBeVisible()
    fireEvent.click(toggle)
    expect(guidance).toBeVisible()
    expect(screen.getByText('引导成功')).toBeVisible()
  })

  it('keeps the completed turn footer and independent reasoning and tool disclosures', () => {
    const props = {
      block: { id: 'turn-final', kind: 'assistant' as const, items: [
        { id: 'reasoning-1', kind: 'reasoning' as const, content: '第一段思考', streaming: false },
        toolItem('tool-1'),
        { id: 'guidance', kind: 'guidance' as const, content: '保留的引导', status: 'completed' as const, finalized: true },
        { id: 'interim', kind: 'message' as const, role: 'assistant' as const, content: '临时正文', level: 'interim' as const },
        { id: 'reasoning-2', kind: 'reasoning' as const, content: '第二段思考', streaming: false },
        toolItem('tool-2'),
        { id: 'final', kind: 'message' as const, role: 'assistant' as const, content: '最终正文', level: 'final' as const },
        { id: 'usage', kind: 'usage' as const, usage: { prompt_tokens: 10, completion_tokens: 2, total_tokens: 12 }, providerRequestCount: 3, elapsedMs: 1200 },
      ] },
      user: 'alice', sessionId: 'session-1', running: false, conversationBusy: '',
      lastUserMessage: { id: 'user-final', kind: 'message' as const, role: 'user' as const, content: '测试问题' }, copiedItem: '', copyMessage: vi.fn(),
      resolvePlan: (plan: PlanSummary) => plan,
      revealPlan: vi.fn(), regenerateLastResponse: vi.fn(), handleWidgetAction: vi.fn(),
    }
    const view = render(<AssistantTurn {...props} />)
    const body = view.container.querySelector('.msg-body')!
    const avatar = screen.getByRole('button', { name: '展开处理过程' })
    expect(avatar.querySelector('.kemo-logo')).not.toBeNull()
    expect(avatar).toHaveAttribute('aria-expanded', 'false')
    const process = body.querySelector<HTMLDivElement>('.assistant-processing')!
    expect(avatar).toHaveAttribute('aria-controls', process.id)
    expect(process.hidden).toBe(true)
    const guidance = within(process).getByText('保留的引导')
    expect(guidance).not.toBeVisible()
    expect(within(process).getByText('引导成功')).not.toBeVisible()
    expect(screen.getByText('最终正文')).toBeVisible()
    expect(screen.getByText('临时正文')).not.toBeVisible()
    expect(Array.from(body.children).map((element) => element.classList[0])).toEqual([
      'assistant-processing', 'assistant-response', 'assistant-turn-footer',
    ])
    expect(Array.from(process.children).map((element) => element.classList[0])).toEqual([
      'trace', 'tool-call', 'guidance-message', 'assistant-response', 'trace', 'tool-call',
    ])
    const footer = body.lastElementChild!
    expect(footer.previousElementSibling).toHaveTextContent('最终正文')
    expect(body.querySelector('.bubble .assistant-turn-footer')).toBeNull()
    expect(body.querySelectorAll('.usage-card')).toHaveLength(1)
    expect(footer.querySelectorAll('.usage-summary-chip')).toHaveLength(6)
    const actions = footer.querySelector('.assistant-turn-actions')!
    expect(actions.previousElementSibling).toHaveClass('assistant-turn-usage')
    expect(Array.from(actions.children).map((button) => button.getAttribute('aria-label'))).toEqual([
      '重试智能体回复', '复制智能体回复',
    ])
    fireEvent.click(actions.querySelector('.assistant-turn-retry')!)
    expect(props.regenerateLastResponse).toHaveBeenCalledOnce()

    fireEvent.click(avatar)
    expect(avatar).toHaveAccessibleName('折叠处理过程')
    expect(avatar.querySelector('.lucide-chevron-up')).not.toBeNull()
    expect(process).toBeVisible()
    expect(guidance).toBeVisible()
    const reasoning = body.querySelector('.trace-head')!
    const tool = body.querySelector('.tool-call-head')!
    expect(reasoning).toHaveAttribute('aria-expanded', 'false')
    expect(tool).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(tool)
    expect(tool).toHaveAttribute('aria-expanded', 'true')
    expect(reasoning).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(reasoning)
    expect(reasoning).toHaveAttribute('aria-expanded', 'true')
    expect(tool).toHaveAttribute('aria-expanded', 'true')
    fireEvent.click(tool)
    expect(tool).toHaveAttribute('aria-expanded', 'false')
    expect(reasoning).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText('临时正文')).toBeVisible()
    expect(screen.getByText('最终正文')).toBeVisible()
    fireEvent.click(avatar)
    expect(guidance).not.toBeVisible()
    expect(screen.getByText('最终正文')).toBeVisible()
  })

  it('历史回放展开后保留工具、引导和两段临时正文的顺序', () => {
    const base = (seq: number) => ({ card_id: `card-${seq}`, integration_id: 'i_1', seq, created_at: '' })
    const text = (seq: number, content: string, level: 'interim' | 'final' = 'interim'): HistoryResponse['cards'][number] => ({
      ...base(seq), raw_kind: 'agent_text', raw_level: level,
      message: { role: 'assistant', content, ...(!content ? { reasoning_items: [
        { item_id: 'shared-id', response_id: `resp-${seq}`, content: `思考${seq}` },
      ] } : {}) },
    })
    const tool = (seq: number): HistoryResponse['cards'][number] => ({
      ...base(seq), raw_kind: 'tool_result', raw_level: null,
      tool: { execution_id: `exec-${seq}`, call_id: `call-${seq}`, name: `工具${seq}`, status: 'success',
        seq, elapsed_ms: 0, arguments_text: '{}', arguments_truncated: false, result_text: 'ok', result_truncated: false },
    })
    const guidance = (seq: number, content: string): HistoryResponse['cards'][number] => ({
      ...base(seq), raw_kind: 'user_text', raw_level: 'guidance',
      message: { role: 'user', content, guidance_id: `guide-${seq}` },
    })
    const items = buildHistoryItems(cardHistory({
      cards: [text(1, ''), tool(2), text(3, ''), text(4, '第一段临时正文'),
        guidance(5, '先检查另一处'), text(6, ''), tool(7), text(8, '第二段临时正文'),
        guidance(9, '最后补充一条'), text(10, '最终正文', 'final')],
      integrations: [{ integration_id: 'i_1', last_seq: 10, acknowledged_seq: 8,
        usage: { prompt_tokens: 10, completion_tokens: 2 } }],
    }))
    const copyMessage = vi.fn()
    const view = render(<AssistantTurn
      block={{ id: 'historical-turn', kind: 'assistant', items }}
      user="alice"
      sessionId="session-1"
      running={false}
      conversationBusy=""
      lastUserMessage={undefined}
      copiedItem=""
      resolvePlan={(plan) => plan}
      revealPlan={vi.fn()}
      regenerateLastResponse={vi.fn()}
      copyMessage={copyMessage}
      handleWidgetAction={vi.fn()}
    />)
    const body = view.container.querySelector('.msg-body')!
    const process = body.querySelector<HTMLDivElement>('.assistant-processing')!
    expect(process.hidden).toBe(true)
    expect(screen.getByText('先检查另一处')).not.toBeVisible()
    expect(screen.getByText('最后补充一条')).not.toBeVisible()
    expect(screen.getByText('最终正文')).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: '展开处理过程' }))
    expect(Array.from(process.children, (element) =>
      element.querySelector('pre, strong, .bubble')?.textContent)).toEqual([
      '思考1\n\n思考3', '工具2', '第一段临时正文', '先检查另一处', '思考6', '工具7', '第二段临时正文', '最后补充一条',
    ])
    expect(within(process).getByText('引导成功')).toBeVisible()
    expect(within(process).getByText('本轮未生效')).toBeVisible()
    for (const content of ['第一段临时正文', '第二段临时正文']) {
      expect(screen.getByText(content)).toBeVisible()
    }
    fireEvent.click(screen.getByRole('button', { name: '复制智能体回复' }))
    expect(copyMessage).toHaveBeenCalledWith('history_card-10_assistant', '最终正文')
  })

  it('keeps an unfinished turn in its streamed event order', () => {
    const props = {
      block: { id: 'turn-live', kind: 'assistant' as const, items: [
        { id: 'reasoning-live', kind: 'reasoning' as const, content: '先思考', streaming: true },
        toolItem('tool-live'),
        { id: 'interim-live', kind: 'message' as const, role: 'assistant' as const, content: '临时正文', level: 'interim' as const },
        { id: 'reasoning-next', kind: 'reasoning' as const, content: '继续思考', streaming: true },
        { id: 'answer-live', kind: 'message' as const, role: 'assistant' as const, content: '输出中', streaming: true },
      ] },
      user: 'alice', sessionId: 'session-1', running: true, conversationBusy: '',
      lastUserMessage: undefined, copiedItem: '', copyMessage: vi.fn(),
      resolvePlan: (plan: PlanSummary) => plan,
      revealPlan: vi.fn(), regenerateLastResponse: vi.fn(), handleWidgetAction: vi.fn(),
    }
    const view = render(<AssistantTurn {...props} />)
    const body = view.container.querySelector('.msg-body')!
    const process = body.querySelector<HTMLDivElement>('.assistant-processing')!
    expect(process.hidden).toBe(false)
    expect(view.container.querySelector('.assistant-process-toggle')).toBeNull()
    expect(Array.from(process.children, (element) => element.classList[0])).toEqual([
      'trace', 'tool-call', 'assistant-response', 'trace', 'assistant-response',
    ])
  })

  it('does not replay visible text when the final item moves out of the processing group', async () => {
    const id = { response_id: 'r', item_id: 'a' }
    const first = '已经展示的正文'
    const last = '最后一小句'
    const events = [
      { type: 'reasoning_delta', content: '核对' },
      { type: 'text_delta', content: first, ...id },
    ] as const
    const items = events.reduce<ChatItem[]>(reduceRunEvent, [])
    const callbacks = {
      copyMessage: vi.fn(), resolvePlan: (plan: PlanSummary) => plan, revealPlan: vi.fn(),
      regenerateLastResponse: vi.fn(), handleWidgetAction: vi.fn(),
    }
    const show = (items: ChatItem[]) => <AssistantTurn {...callbacks}
      block={{ id: 'same-turn', kind: 'assistant', items }}
      user="alice" sessionId="session-1" running={false}
      revealItems={items.filter(item => item.kind === 'message' && item.role === 'assistant'
        && Boolean(item.streaming))} conversationBusy=""
      lastUserMessage={{ id: 'q', kind: 'message', role: 'user', content: '检查一下' }} copiedItem="" />
    const view = render(show(items))
    await waitFor(() => expect(view.container.querySelector('.assistant-processing .stream-text-reveal')).not.toBeNull())
    const completed = reduceRunEvent(reduceRunEvent(items, { type: 'text_delta', content: last, ...id }), {
      type: 'done', metadata: { status: 'completed', text: first + last, final_item_ids: ['a'] },
    })
    view.rerender(show(completed))
    const answer = view.container.querySelector('.msg-body > .assistant-response')!
    expect(answer).toHaveTextContent(first + last)
    expect(answer.querySelector('.stream-text-reveal')).toBeNull()
    expect(view.container.querySelector<HTMLDivElement>('.assistant-processing')?.hidden).toBe(true)
    expect(screen.getByRole('button', { name: '重试智能体回复' })).toBeEnabled()
  })

  it.each(['partial', 'failed', 'cancelled', 'limited'])('非正常终态 %s 不把阶段正文藏成已完成过程', (status) => {
    const events = [
      { type: 'reasoning_delta', content: '已有分析' },
      { type: 'text_delta', content: '已有进度' },
      { type: 'tool_call_start', tool_call_id: 'read-1', tool_name: 'file' },
      { type: 'tool_call_result', tool_call_id: 'read-1', result: { ok: false }, metadata: { status: 'timed_out_running' } },
      { type: 'done', metadata: { status } },
    ] as const
    const items = events.reduce<ChatItem[]>(reduceRunEvent, [])
    render(<ChatStreamFixture items={items} />)
    expect(screen.getByText('已有进度')).toBeVisible()
    expect(screen.getByRole('button', { name: '思考过程' })).toBeVisible()
    expect(screen.getByRole('button', { name: /file/ }).querySelector('.tool-call-status'))
      .toHaveAccessibleName('超时后未确认退出')
    expect(screen.queryByRole('button', { name: '展开处理过程' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '复制智能体回复' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '重试智能体回复' })).toBeInTheDocument()
  })

  it('keeps final response statistics visible without an empty process disclosure', () => {
    const props = {
      block: { id: 'turn-only-final', kind: 'assistant' as const, items: [
        { id: 'final-only', kind: 'message' as const, role: 'assistant' as const, content: '直接回答', level: 'final' as const },
        { id: 'usage-only', kind: 'usage' as const, usage: { prompt_tokens: 10, completion_tokens: 2 } },
      ] },
      user: 'alice', sessionId: 'session-1', running: false, conversationBusy: '',
      lastUserMessage: undefined, copiedItem: '', copyMessage: vi.fn(),
      resolvePlan: (plan: PlanSummary) => plan,
      revealPlan: vi.fn(), regenerateLastResponse: vi.fn(), handleWidgetAction: vi.fn(),
    }
    const view = render(<AssistantTurn {...props} />)
    const body = view.container.querySelector('.msg-body')!
    expect(body.querySelector('.assistant-processing')).toBeNull()
    expect(view.container.querySelector('.assistant-process-toggle')).toBeNull()
    expect(Array.from(body.children).map((element) => element.classList[0])).toEqual([
      'assistant-response', 'assistant-turn-footer',
    ])
    expect(body.textContent).toContain('直接回答')
    expect(body.querySelector(':scope > .assistant-turn-footer .usage-card')).not.toBeNull()
  })
})
