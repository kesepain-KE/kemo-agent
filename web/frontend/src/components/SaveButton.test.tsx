import { act, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { SaveButton } from './SaveButton'

afterEach(() => { vi.useRealTimers() })

it('同一个按钮等待成功回执，避免重复提交，短暂亮勾后恢复', async () => {
  vi.useFakeTimers()
  let finish!: (saved: boolean) => void
  const save = vi.fn(() => new Promise<boolean>(resolve => { finish = resolve }))
  render(<SaveButton label="保存配置" onSave={save} />)
  const button = screen.getByRole('button', { name: '保存配置' })
  fireEvent.click(button)
  expect(button).toBeDisabled()
  expect(button).toHaveAttribute('data-phase', 'pending')
  expect(button.nextElementSibling).toHaveAttribute('aria-live', 'polite')
  fireEvent.click(button)
  expect(save).toHaveBeenCalledTimes(1)
  await act(async () => finish(true))
  expect(button).toHaveAttribute('data-phase', 'saved')
  expect(button.nextElementSibling).toHaveAttribute('aria-hidden', 'true')
  expect(button).toHaveAccessibleName('保存配置')
  act(() => vi.advanceTimersByTime(1800))
  expect(button).toHaveAttribute('data-phase', 'idle')
  expect(button.nextElementSibling).toHaveAttribute('aria-live', 'polite')
})

it('中止、多目标部分失败、请求拒绝均不亮勾，重试成功后旧计时器不影响新回执', async () => {
  vi.useFakeTimers()
  const save = vi.fn<() => Promise<boolean> | void>().mockReturnValueOnce(undefined)
    .mockResolvedValueOnce(false).mockRejectedValueOnce(new Error('failed')).mockResolvedValue(true)
  render(<SaveButton label="保存配置" onSave={save} />)
  const button = screen.getByRole('button')
  for (let i = 0; i < 3; i++) {
    await act(async () => { fireEvent.click(button) })
    expect(button).toHaveAttribute('data-phase', 'idle')
  }
  await act(async () => { fireEvent.click(button) })
  act(() => vi.advanceTimersByTime(1200))
  await act(async () => { fireEvent.click(button) })
  act(() => vi.advanceTimersByTime(800))
  expect(button).toHaveAttribute('data-phase', 'saved')
})
