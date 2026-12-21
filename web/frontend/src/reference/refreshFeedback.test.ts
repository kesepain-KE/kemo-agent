import { afterEach, expect, it, vi } from 'vitest'
import { manualRefresh } from './shared.js'

afterEach(() => {
  document.querySelector('.toast-stack')?.remove()
  vi.restoreAllMocks()
  vi.useRealTimers()
})

it('手动刷新等待真实结果，失败、部分失败与异常不报成功', async () => {
  let done!: (result: { isSuccess: boolean }) => void
  const pending = manualRefresh(() => new Promise<{ isSuccess: boolean }>(resolve => { done = resolve }), 'read')
  const result = () => document.querySelector('[data-slot="refresh-result"]')?.textContent
  expect(result()).toBeUndefined()
  done({ isSuccess: true })
  await pending
  expect(result()).toContain('重新读取成功')
  await manualRefresh(async () => [{ isSuccess: true }, { isSuccess: false }], 'read')
  expect(result()).toContain('读取失败')
  await manualRefresh(async () => { throw new Error('offline') })
  expect(result()).toContain('刷新失败')
  await manualRefresh(async () => true)
  expect(result()).toContain('刷新成功')
  expect(document.querySelectorAll('.toast')).toHaveLength(1)
})

it('迟到结果不覆盖最后一次点击的状态', async () => {
  let done!: (result: boolean) => void
  const first = manualRefresh(() => new Promise<boolean>(resolve => { done = resolve }))
  await manualRefresh(async () => false)
  done(true)
  await first
  expect(document.querySelector('[data-slot="refresh-result"]')).toHaveTextContent('刷新失败')
})

it('连续第五和第十次才弹彩蛋，超时重新计数且不追加请求', async () => {
  vi.useFakeTimers()
  let now = 100000
  vi.spyOn(performance, 'now').mockImplementation(() => now)
  const request = vi.fn(async () => true)
  const egg = () => document.querySelector('[data-slot="refresh-egg"]')
  for (let i = 1; i <= 14; i++) {
    if (i === 5) now += 2100
    now += 100
    await manualRefresh(request, i % 2 ? 'read' : 'refresh')
    if (i === 9 || i === 14) {
      expect(egg()).toHaveTextContent('我已经很努力在刷新了Σ(ﾟДﾟ)！！！')
      egg()?.remove()
    } else expect(egg()).toBeNull()
  }
  expect(request).toHaveBeenCalledTimes(14)
})
