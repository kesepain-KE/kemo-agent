import { fireEvent, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { expect, it, vi } from 'vitest'
import { cardHistory } from '../test/cardHistory'
import { getHistory } from '../api/client'
import { HistoryProcess } from './HistoryProcess'
import { mergeChronologicalPages, mergeHistoryPages } from './chatHistory'

vi.mock('../api/client', async (original) => ({
  ...await original<typeof import('../api/client')>(), getHistory: vi.fn(),
}))

it('uses opposite input orders for the process and conversation while preserving both edges', () => {
  const first = cardHistory({ pagination: { first_seq: 41, last_seq: 80, next_before: 41, has_more_before: true } })
  const last = cardHistory({ pagination: { first_seq: 81, last_seq: 120, has_more_after: true } })
  for (const result of [mergeChronologicalPages([first, last]), mergeHistoryPages([last, first])]) {
    expect(result?.pagination).toMatchObject({
      first_seq: 41, last_seq: 120, next_before: 41, has_more_before: true, has_more_after: true,
    })
  }
})

it('never opens or requests a folded process on an outer scroll or rerender', async () => {
  const client = new QueryClient()
  vi.mocked(getHistory).mockResolvedValue(cardHistory({}))
  const view = (lastSeq: number) => <QueryClientProvider client={client}>
    <div className="chat-scroll"><HistoryProcess id="process" user="alice" sessionId="s"
      integrationId="turn" lastSeq={lastSeq} renderItem={() => null} /></div>
  </QueryClientProvider>
  const app = render(view(4000))
  app.rerender(view(4001))
  fireEvent.scroll(app.container.firstElementChild!)
  expect(getHistory).not.toHaveBeenCalled()
  const toggle = screen.getByRole('button', { name: '展开处理过程' })
  fireEvent.click(toggle)
  expect(getHistory).toHaveBeenCalledWith('alice', 's', { view: 'process', integrationId: 'turn', limit: 40 }, expect.anything())
  fireEvent.click(toggle)
  app.rerender(view(4002))
  expect(toggle).toHaveAttribute('aria-expanded', 'false')
  expect(getHistory).toHaveBeenCalledTimes(1)
})
