import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { http, HttpResponse } from 'msw'
import { expect, it } from 'vitest'
import { server, tokenReportFixture } from '../test/server'
import { UsageExplorer } from './UsageExplorer'

const endpoint = '/api/users/kesepain/runtime/tokens'
const session = JSON.stringify(['web', 's1'])
const entry = {
  last_seen: '2026-07-21T09:10:12.000000+08:00', sent_tokens: 30, received_tokens: 12,
  cached_tokens: 0, cache_base: 30, cache_rate: 0, total_tokens: 42, request_count: 1,
  tool_count: 1, estimated_count: 0, unknown_count: 0,
}

function mount(current = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}>
    <UsageExplorer user="kesepain" sessionId="s1" current={current} />
  </QueryClientProvider>)
}

async function press(name: string) {
  fireEvent.click(await screen.findByRole('button', { name }))
}

it('按对话、子智能体和工具调用逐级下钻，展开保留 0% 与未知的区别，清除筛选重置分页', async () => {
  const calls: URLSearchParams[] = []
  const ids: Record<string, string> = { session, agent: 'worker', task: 'child-1', tool: 'multimodal',
    call: 'call-1', request: 'request-1' }
  server.use(http.get(endpoint, ({ request }) => {
    const params = new URL(request.url).searchParams
    calls.push(params)
    const dimension = params.get('dimension')!
    const page = Number(params.get('page'))
    const id = ids[dimension] || 'turn-1'
    const row = { ...entry, id, title: '工程对话', agent: 'worker', tool: 'multimodal', model: 'vision' }
    return HttpResponse.json({ ...tokenReportFixture(), page, more: page === 1, dimension,
      rows: [page === 1 ? row : { ...row, id: 'request-2', cache_base: 0, unknown_count: 1 }] })
  }))
  mount()
  const drill = async (text: string) => {
    fireEvent.click(await screen.findByText(text))
    await press('筛选此项 ›')
  }
  await drill('工程对话')
  await screen.findByText('turn-1')
  await press('子智能体')
  await drill('worker')
  await drill('worker · child-1')
  await screen.findByText('worker · multimodal · vision')
  await press('工具')
  await drill('multimodal')
  await drill('multimodal · call-1')
  const request = await screen.findByText('worker · multimodal · vision')
  expect(Object.fromEntries(calls.at(-1)!)).toMatchObject({
    period: 'today', dimension: 'request', session, agent: 'worker', task: 'child-1',
    tool: 'multimodal', call: 'call-1', page: '1',
  })
  expect(request.closest('button')).toHaveTextContent('0.0%')
  await press('下一页')
  fireEvent.click(await screen.findByText('worker · multimodal · vision'))
  await screen.findByText('request-2')
  expect(screen.getByText('用量未知 1')).toBeVisible()
  expect(calls.at(-1)?.get('page')).toBe('2')
  await press('清除筛选')
  expect(await screen.findByText('工程对话')).toBeVisible()
  expect(Object.fromEntries(calls.at(-1)!)).toEqual({ period: 'today', dimension: 'session', page: '1' })
})

it('当前对话默认显示全部，切换统计周期保留归属，月度和日趋势显示真实时间刻度', async () => {
  const calls: URLSearchParams[] = []
  server.use(http.get(endpoint, ({ request }) => {
    const params = new URL(request.url).searchParams
    calls.push(params)
    const data = tokenReportFixture()
    const period = params.get('period')
    const unit = period === 'all' || period === 'year' ? 'month' : 'day'
    const labels = unit === 'month' ? ['2026-07'] : ['2026-07-20', '2026-07-21']
    return HttpResponse.json({ ...data, retention_days: 730, period, dimension: params.get('dimension'),
      tokens: { ...data.tokens, unit, labels, trend: labels.map(() => 42) } })
  }))
  mount(true)
  const plot = await screen.findByRole('slider', { name: '月度趋势' })
  expect(screen.getByText('保留 730 天')).toBeVisible()
  expect(Object.fromEntries(calls[0])).toMatchObject({ period: 'all', dimension: 'turn', session })
  expect(plot.querySelector('circle')).toHaveAttribute('cx', '50%')
  fireEvent.keyDown(plot, { key: 'End' })
  expect(screen.getByRole('tooltip')).toHaveTextContent('2026-07')
  for (const [name, period] of [['近一年', 'year'], ['近 30 天', '30d'], ['近 7 天', '7d']]) {
    await press(name)
    await waitFor(() => expect(calls.at(-1)?.get('period')).toBe(period))
    expect(calls.at(-1)?.get('session')).toBe(session)
  }
  const daily = await screen.findByRole('slider', { name: '每日趋势' })
  fireEvent.keyDown(daily, { key: 'End' })
  expect(within(daily).getByRole('tooltip')).toHaveTextContent('2026-07-21')
  await press('当前对话空间')
  await waitFor(() => expect(calls.at(-1)?.has('session')).toBe(false))
})

it('服务返回破损计量时显示读取错误，允许重试，不拿其他范围的数据顶替', async () => {
  let failed = true
  server.use(http.get(endpoint, () => HttpResponse.json(failed
    ? { ...tokenReportFixture(), rows: [{ id: 'bad' }] } : tokenReportFixture())))
  mount()
  expect(await screen.findByRole('alert')).toHaveTextContent('读取失败')
  expect(screen.queryByRole('slider')).toBeNull()
  failed = false
  await press('重试')
  expect(await screen.findByRole('slider')).toBeVisible()
})
