import { fireEvent, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { http, HttpResponse } from 'msw'
import { server, tokenReportFixture } from '../test/server'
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

it('欢迎页只提供统计周期、概览和趋势，不挂载下钻明细，读取失败仍可重试', async () => {
  let fail = true
  const report = tokenReportFixture()
  server.use(http.get('/api/users/kesepain/runtime/tokens', ({ request }) => {
    const period = new URL(request.url).searchParams.get('period')
    if (period === '7d' && fail) return HttpResponse.error()
    const labels = Array.from({ length: 7 }, (_, i) => `2026-07-${15 + i}`)
    const trend = report.tokens.trend.slice(0, labels.length)
    const tokens = period === '7d' ? {
      ...report.tokens, unit: 'day', start: labels[0], labels, trend,
      hourly: trend.map(total => ({ sent_tokens: total - 2, received_tokens: 2, cached_tokens: 1, request_count: 1 })),
    } : report.tokens
    return HttpResponse.json({ ...report, period, retention_days: 730, tokens })
  }))
  render(<QueryClientProvider client={new QueryClient()}>
    <WelcomeMetrics user="kesepain" tokens={{ ...report.tokens, unit: 'hour' }} />
  </QueryClientProvider>)
  fireEvent.click(screen.getByRole('button', { name: /总 Token/ }))
  const dialog = within(document.querySelector('dialog')!)
  expect(await dialog.findByText('保留 730 天')).toBeVisible()
  expect(dialog.getByRole('slider', { name: '24 小时趋势' })).toBeVisible()
  expect(dialog.queryByRole('group', { name: '统计维度' })).toBeNull()
  const periods = dialog.getByRole('group', { name: '统计周期' })
  expect(periods.querySelector('.selection-pill')).toBeInTheDocument()
  fireEvent.click(within(periods).getByText('近 7 天'))
  expect(await dialog.findByRole('alert')).toHaveTextContent('读取失败')
  expect(dialog.queryByRole('slider')).toBeNull()
  fail = false
  fireEvent.click(dialog.getByText('重试'))
  const daily = await dialog.findByRole('slider', { name: '每日趋势' })
  expect(daily).toBeVisible()
  expect(daily).toHaveAttribute('aria-valuemax', '6')
  fireEvent.keyDown(daily, { key: 'End' })
  expect(daily).toHaveAttribute('aria-valuetext', expect.stringContaining('2026-07-21'))
  expect(dialog.queryByRole('group', { name: '统计维度' })).toBeNull()
  expect(dialog.getByRole('group', { name: '统计周期' })).toBe(periods)
})
