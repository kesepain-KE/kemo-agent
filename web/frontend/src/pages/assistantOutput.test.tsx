import { fireEvent, render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { cardHistory } from '../test/cardHistory'
import { AssistantTurn } from './ChatPageView'
import { buildHistoryItems, reduceRunEvent } from './chatState'

it.each(['stream', 'history'] as const)('保留 %s 正文中的括号、内联代码和复制原文', async (mode) => {
  const content = '不能登录（后台拦截了异常会话）。 (backend blocked this session)\n\n例如：`f(status=duplicate_blocked)`'
  const items = mode === 'stream'
    ? reduceRunEvent(reduceRunEvent([], {
      type: 'text_delta', content, response_id: 'response', item_id: 'answer',
    }), { type: 'done', metadata: { status: 'completed', text: content, final_item_ids: ['answer'] } })
    : buildHistoryItems(cardHistory({
      cards: [{ card_id: 'answer', integration_id: 'integration', seq: 1, created_at: '',
        raw_kind: 'agent_text', raw_level: 'final', message: { role: 'assistant', content } }],
      integrations: [{ integration_id: 'integration', last_seq: 1, acknowledged_seq: 1 }],
    }))
  const copyMessage = vi.fn()
  render(<AssistantTurn block={{ id: 'test-turn', kind: 'assistant', items }}
    user="alice" sessionId="session-1" running={false} conversationBusy="" lastUserMessage={undefined}
    copiedItem="" copyMessage={copyMessage} resolvePlan={plan => plan} revealPlan={vi.fn()}
    regenerateLastResponse={vi.fn()} handleWidgetAction={vi.fn()} />)

  expect(await screen.findByText('不能登录（后台拦截了异常会话）。 (backend blocked this session)')).toBeVisible()
  expect(await screen.findByText('f(status=duplicate_blocked)', { selector: 'code' })).toBeVisible()
  fireEvent.click(screen.getByRole('button', { name: '复制智能体回复' }))
  expect(copyMessage).toHaveBeenCalledExactlyOnceWith(expect.any(String), content)
})
