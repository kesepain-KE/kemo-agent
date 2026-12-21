import { fireEvent, render, screen, within } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { RecentFan, WelcomeMetrics } from './WelcomeCards'

it('叠卡收起时禁用后排，展开后保留任务跳转，收回不丢顺序', () => {
  const tasks = ['甲', '乙', '丙'].map(title => ({ title, id: title, schedule: '', nextRun: '', status: 'enabled' as const }))
  const schedule = vi.fn()
  const { container } = render(<RecentFan tasks={tasks} onHub={vi.fn()} onSchedule={schedule} />)
  const cards = container.querySelectorAll('.recent-task')
  expect(cards[1]).toHaveAttribute('inert')
  fireEvent.click(cards[0])
  expect(schedule).not.toHaveBeenCalled()
  expect(cards[2]).not.toHaveAttribute('inert')
  fireEvent.click(cards[1])
  expect(schedule).toHaveBeenCalledOnce()
  fireEvent.click(screen.getByRole('button', { name: '收起近期活动' }))
  expect(cards[1]).toHaveAttribute('inert')
  expect(cards[0]).toHaveTextContent('甲')
})

it('首页放大复用小时明细，点击输出卡聚焦接收，关后不残留面板', () => {
  const tokens = {
    date: '2026-12-20', timezone: 'UTC', trend: [10, 12], sent_tokens: 16, received_tokens: 6,
    cached_tokens: 8, total_tokens: 22, request_count: 2, cache_rate: 50, estimated: false,
    hourly: [2, 4].map(received_tokens => ({ sent_tokens: 8, received_tokens, cached_tokens: 4, request_count: 1 })),
  }
  render(<WelcomeMetrics tokens={tokens} />)
  const trigger = screen.getByRole('button', { name: /输出 Token/ })
  fireEvent.click(trigger)
  const dialog = document.querySelector('dialog')!
  expect(dialog.querySelector('[data-series=received_tokens]')).toHaveAttribute('data-focused', 'true')
  const plot = within(dialog).getByRole('slider')
  fireEvent.keyDown(plot, { key: 'End' })
  expect(within(dialog).getByRole('tooltip')).toBeInTheDocument()
  expect(fireEvent.keyDown(plot, { key: 'Escape' })).toBe(false)
  expect(within(dialog).queryByRole('tooltip')).toBeNull()
  expect(fireEvent.keyDown(plot, { key: 'Escape' })).toBe(true)
  fireEvent.click(within(dialog).getByLabelText('关闭'))
  expect(dialog).not.toBeInTheDocument()
  expect(trigger).toHaveFocus()
})
