import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createMemoryRouter, Outlet, RouterProvider, useSearchParams } from 'react-router-dom'
import { http, HttpResponse } from 'msw'
import { expect, it } from 'vitest'
import type { ShellOutletContext } from './appShellTypes'
import { ReferencePage } from '../reference/ReferencePage'
import { server } from '../test/server'

function ScopedOutlet() {
  const [params] = useSearchParams()
  return <Outlet context={{ user: params.get('user')!, sessionId: 's1', chatRunning: false } satisfies Partial<ShellOutletContext>} />
}

it('切换用户时清除定时任务草稿，丢弃旧用户迟到的详情和保存响应', async () => {
  const task = { task_id: 'cron_shared_id', type: 'daily', time: '09:00', status: 'enabled', user_defined: true }
  const path = '/api/users/:user/tasks/crons/cron_shared_id'
  let oldReadAbort = false
  let oldReads = 0
  let finishRead!: () => void
  let releaseRead!: () => void
  let finishSave!: () => void
  let releaseSave!: () => void
  const heldRead = new Promise<void>(resolve => { releaseRead = resolve })
  const readFinished = new Promise<void>(resolve => { finishRead = resolve })
  const heldSave = new Promise<void>(resolve => { releaseSave = resolve })
  const saveFinished = new Promise<void>(resolve => { finishSave = resolve })
  const writes: Array<{ user: string; body: unknown }> = []
  server.use(
    http.get('/api/users/:user/tasks', ({ params }) => HttpResponse.json({
      user: params.user, plans: [], executions: [], cron_tasks: [{ ...task, title: params.user === 'alice' ? 'Alice 的任务' : 'Bob 的任务' }],
      summary: { active_plans: 0, waiting_plans: 0, enabled_crons: 1, completed_plans: 0 },
    })),
    http.get(path, async ({ params, request }) => {
      if (params.user === 'alice' && ++oldReads === 2) {
        request.signal.addEventListener('abort', () => { oldReadAbort = true }, { once: true })
        await heldRead
        finishRead()
      }
      return HttpResponse.json({ cron_task: { ...task,
        title: params.user === 'alice' ? 'Alice 的任务' : 'Bob 的任务', prompt: '执行内容' } })
    }),
    http.put(path, async ({ params, request }) => {
      writes.push({ user: String(params.user), body: await request.json() })
      await heldSave
      finishSave()
      return HttpResponse.json({ updated: true })
    }),
  )
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const router = createMemoryRouter([{ element: <ScopedOutlet />, children: [{ path: '/tasks', element: <ReferencePage /> }] }],
    { initialEntries: ['/tasks?tab=cron&user=alice'] })
  const view = render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>)
  try {
    await screen.findByText('Alice 的任务', { selector: '.entry-title' })
    await waitFor(() => expect(oldReads).toBe(1))
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    await waitFor(() => expect(oldReads).toBe(2))
    await act(() => router.navigate('/tasks?tab=cron&user=bob'))
    await waitFor(() => expect(oldReadAbort).toBe(true))
    await act(async () => { releaseRead(); await readFinished })
    expect(screen.queryByRole('dialog', { name: '编辑定时任务' })).not.toBeInTheDocument()

    await act(() => router.navigate('/tasks?tab=cron&user=alice'))
    await screen.findByText('Alice 的任务', { selector: '.entry-title' })
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    const oldDialog = await screen.findByRole('dialog', { name: '编辑定时任务' })
    fireEvent.input(within(oldDialog).getByRole('textbox', { name: '任务名称' }), { target: { value: 'Alice 的提交' } })
    fireEvent.click(within(oldDialog).getByRole('button', { name: '保存修改' }))
    await waitFor(() => expect(writes).toEqual([{ user: 'alice', body: {
      title: 'Alice 的提交', prompt: '执行内容', type: 'daily', time: '09:00', start_date: null, end_date: null, max_runs: null,
    } }]))
    await act(() => router.navigate('/tasks?tab=cron&user=bob'))
    await screen.findByText('Bob 的任务', { selector: '.entry-title' })
    expect(oldDialog).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    const newDialog = await screen.findByRole('dialog', { name: '编辑定时任务' })
    const title = within(newDialog).getByRole('textbox', { name: '任务名称' })
    expect(title).toHaveValue('Bob 的任务')
    fireEvent.input(title, { target: { value: 'Bob 的草稿' } })
    await act(async () => { releaseSave(); await saveFinished })
    expect(screen.getByRole('dialog', { name: '编辑定时任务' })).toBe(newDialog)
    expect(title).toHaveValue('Bob 的草稿')
    expect(screen.queryByText('定时任务已更新')).not.toBeInTheDocument()
    expect(writes).toHaveLength(1)
  } finally {
    releaseRead(); releaseSave(); view.unmount(); router.dispose(); client.clear()
  }
})
