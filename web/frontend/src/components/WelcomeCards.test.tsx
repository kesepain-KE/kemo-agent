import { fireEvent, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { http, HttpResponse } from 'msw'
import { server, tokenReportFixture } from '../test/server'
import { expect, it, vi } from 'vitest'
import { WelcomeTasks, WelcomeMetrics } from './WelcomeCards'

it('近期活动常展开，最多显示前三项，每张卡片都能直接进入定时任务', () => {
  const tasks = ['甲', '乙', '丙', '丁'].map(title => ({ title, id: title, schedule: '', nextRun: '', status: 'enabled' as const }))
  const onSchedule = vi.fn()
  const onHub = vi.fn()
  const view = (count: number) => <WelcomeTasks tasks={tasks.slice(0, count)} onHub={onHub} onSchedule={onSchedule} />
  const { rerender } = render(view(2))
  expect(screen.getAllByRole('button')).toHaveLength(3)
  fireEvent.click(screen.getByRole('button', { name: /甲/ }))
  expect(onSchedule).toHaveBeenCalledOnce()
  rerender(view(4))
  expect(screen.getAllByRole('button')).toHaveLength(4)
  expect(screen.queryByText('丁')).toBeNull()
  for (const title of ['甲', '乙', '丙']) {
    const card = screen.getByRole('button', { name: new RegExp(title) })
    expect(card).not.toHaveAttribute('inert')
    fireEvent.click(card)
  }
  expect(onSchedule).toHaveBeenCalledTimes(4)
  fireEvent.click(screen.getByRole('button', { name: '任务中枢' }))
  expect(onHub).toHaveBeenCalledOnce()
  rerender(view(0))
  expect(screen.getByText('暂无待执行的定时任务')).toBeVisible()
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
