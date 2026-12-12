import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { beijingDateTimeInput, CronEditorDialog } from './CronEditorDialog'
import type { CronTaskSummary } from '../types/api'

describe('cron editor scheduling parity', () => {
  it('converts UTC timestamps and leaves an unchanged schedule out of the update', async () => {
    expect(beijingDateTimeInput('2026-10-25T01:30:00Z')).toBe('2026-10-25T09:30')
    const save = vi.fn().mockResolvedValue(undefined)
    render(<CronEditorDialog task={{ title: 'single', type: 'once', next_run_at: '2026-10-25T01:30:40Z' } as CronTaskSummary} pending={false} error="" onSave={save} onClose={() => {}} />)
    const time = screen.getByLabelText('执行时间（北京时间）')
    expect(time).toHaveValue('2026-10-25T09:30')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(save).toHaveBeenCalledWith({ title: 'single', type: 'once' }))
    fireEvent.change(time, { target: { value: '2030-10-25T09:31' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(save).toHaveBeenLastCalledWith({ title: 'single', type: 'once', next_run_at: '2030-10-25T09:31:00+08:00' }))
  })
  it('rejects invalid weekly dates before sending a write', () => {
    const save = vi.fn()
    render(<CronEditorDialog pending={false} error="" onSave={save} onClose={() => {}} />)
    fireEvent.change(screen.getByLabelText('任务标题'), { target: { value: 'weekly' } })
    fireEvent.change(screen.getByLabelText('执行内容'), { target: { value: 'test only' } })
    fireEvent.change(screen.getByLabelText('任务类型'), { target: { value: 'weekly' } })
    fireEvent.change(screen.getByLabelText('星期（1=周一，7=周日）'), { target: { value: '0,8' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(screen.getByText('星期必须为 1–7 的整数')).toBeInTheDocument()
    expect(save).not.toHaveBeenCalled()
  })

  it('clears a task override only when the user switches back to inheritance', async () => {
    const save = vi.fn().mockResolvedValue(undefined)
    render(<CronEditorDialog task={{ title: 'daily', type: 'daily', timeout: 120 } as CronTaskSummary}
      pending={false} error="" onSave={save} onClose={() => {}} />)
    expect(screen.getByLabelText('单次执行时限')).toHaveValue('custom')
    expect(screen.getByRole('spinbutton', { name: '时限秒数' })).toHaveValue(120)
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1))
    expect(save.mock.calls[0][0]).not.toHaveProperty('timeout')
    expect(save.mock.calls[0][0]).not.toHaveProperty('clear_timeout')
    fireEvent.change(screen.getByLabelText('单次执行时限'), { target: { value: 'inherit' } })
    expect(screen.queryByRole('spinbutton', { name: '时限秒数' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(save).toHaveBeenLastCalledWith(expect.objectContaining({ clear_timeout: true })))
  })

  it('hides inactive retry options and validates delays before updating policy', async () => {
    const save = vi.fn().mockResolvedValue(undefined)
    render(<CronEditorDialog task={{ title: 'daily', type: 'daily', time: '09:00' } as CronTaskSummary}
      pending={false} error="" onSave={save} onClose={() => {}} />)
    const count = screen.getByRole('spinbutton', { name: '最大重试次数' })
    expect(count).toHaveValue(0)
    expect(screen.queryByLabelText('首次重试间隔（秒）')).not.toBeInTheDocument()
    const submit = screen.getByRole('button', { name: '保存' })
    fireEvent.change(count, { target: { value: '11' } })
    fireEvent.click(submit)
    expect(screen.getByText('重试次数或间隔超出有效范围。')).toBeVisible()
    fireEvent.change(count, { target: { value: '2' } })
    fireEvent.change(screen.getByLabelText('首次重试间隔（秒）'), { target: { value: '300' } })
    const max = screen.getByLabelText('最大重试间隔（秒）')
    fireEvent.change(max, { target: { value: '299' } })
    fireEvent.click(submit)
    expect(screen.getByText('最大重试间隔不能小于首次重试间隔。')).toBeVisible()
    expect(save).not.toHaveBeenCalled()
    expect(screen.getByText('重试会重新执行任务，可能重复产生副作用。')).toBeVisible()
    fireEvent.change(max, { target: { value: '1200' } })
    fireEvent.click(screen.getByLabelText('超时后重试'))
    fireEvent.click(submit)
    await waitFor(() => expect(save).toHaveBeenCalledWith(expect.objectContaining({
      retry_max_retries: 2, retry_initial_seconds: 300, retry_max_seconds: 1200, retry_on_timeout: true,
    })))
  })
})
