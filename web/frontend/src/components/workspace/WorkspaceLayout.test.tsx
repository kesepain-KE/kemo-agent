import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { http, HttpResponse } from 'msw'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { openWorkspaceBlank, openWorkspaceJobs, openWorkspacePath, openWorkspaceSummary, useWorkspaceStore } from '../../store/workspace'
import { refreshSessionSummary } from '../../api/sessionSummary'
import { server } from '../../test/server'
import { WorkspaceLauncher, WorkspaceLayout } from './WorkspaceLayout'
import { ShellJobLink, shellJobId } from './ShellJobLink'

vi.mock('../../reference/FilePreview', () => ({
  FilePreview: ({ file, active }: { file: { name: string }; active: boolean }) =>
    <input aria-label={`Preview ${file.name}`} data-active={active} defaultValue="" />,
}))
vi.mock('./ShellJobs', () => ({ ShellJobs: () => <p>Jobs view</p>, ShellJobView: () => <p>Job view</p> }))
beforeEach(() => {
  useWorkspaceStore.setState({ users: {} })
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue({ width: 1300, right: 1500 } as DOMRect)
})
afterEach(() => vi.restoreAllMocks())

it('keeps the member workspace free of instance administration controls', () => {
  openWorkspaceBlank('alice')
  render(<WorkspaceLayout user="alice" sessionId="s1" isMember><span>Chat</span></WorkspaceLayout>)
  expect(screen.getByRole('button', { name: '智能体任务' })).toBeVisible()
  expect(screen.queryByRole('button', { name: '能力安装任务' })).toBeNull()
  expect(screen.queryByRole('button', { name: '模块操控台' })).toBeNull()
})

it('opens on an editable scratchpad by default; job lists require an explicit entry and instance console is absent', () => {
  render(<><WorkspaceLauncher user="alice" /><WorkspaceLayout user="alice" sessionId="s1"><span>Chat</span></WorkspaceLayout></>)
  fireEvent.click(screen.getByRole('button', { name: '工作面板' }))
  const panel = within(screen.getByRole('complementary', { name: '工作面板' }))
  expect(panel.getAllByRole('button').slice(0, 8).map(button => button.getAttribute('aria-label'))).toEqual([
    '草稿本', '智能体任务', 'Shell 后台任务', '能力安装任务', '模块操控台', '摘要卡片', '最大化面板', '收起工作面板',
  ])
  expect(screen.getByRole('tab', { name: '草稿本' })).toHaveAttribute('aria-selected', 'true')
  expect(screen.getByRole('textbox', { name: '草稿内容' })).toBeVisible()
  expect(screen.queryByText('Jobs view')).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: '实例终端' })).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Shell 后台任务' }))
  expect(screen.getByText('Jobs view')).toBeVisible()
  expect(useWorkspaceStore.getState().users.alice.activeId).toBe('jobs')
})

it('refreshes the active summary and ignores another session’s late response', async () => {
  const requests: string[] = []
  let stage = 1
  let release!: () => void
  let started!: () => void
  let responded!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  const fetching = new Promise<void>(resolve => { started = resolve })
  const sent = new Promise<void>(resolve => { responded = resolve })
  let holdNext = false
  server.use(http.get('/api/users/alice/sessions/:sessionId/summary-card', async ({ params, request }) => {
    expect(new URL(request.url).searchParams.get('source')).toBe('web')
    const id = String(params.sessionId)
    requests.push(id)
    const revision = stage
    if (id === 's1' && holdNext) {
      started()
      await pending
      responded()
    }
    const summary = id === 's1' ? {
      card_id: 'card-1', seq: 12, view_revision: revision, compression_stage: revision, view_tokens: 200,
      covered_through_seq: 12, absorbed_count: 9, retained_user_seqs: [1], created_at: null,
      format: 'markdown', checkpoint_text: '## 验收交接 ' + revision,
    } : null
    return HttpResponse.json({ session_id: id, source: 'web', has_summary: Boolean(summary), summary,
      context_stats: { active_tokens: 350, active_cards: 4, last_seq: 14, view_epoch: revision },
    })
  }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const layout = (sessionId: string) => (
    <QueryClientProvider client={client}>
      <WorkspaceLayout user="alice" sessionId={sessionId}><span>Chat</span></WorkspaceLayout>
    </QueryClientProvider>
  )
  openWorkspaceSummary('alice')
  const app = render(layout('s1'))
  expect(await screen.findByRole('heading', { name: '验收交接 1' })).toBeVisible()
  expect(screen.getByText('第 1 次压缩')).toBeVisible()
  stage = 2
  act(() => refreshSessionSummary(client, 'alice', 's1'))
  expect(await screen.findByRole('heading', { name: '验收交接 2' })).toBeVisible()
  holdNext = true
  fireEvent.click(screen.getByRole('button', { name: '刷新' }))
  try {
    await fetching
    app.rerender(layout('s2'))
    expect(await screen.findByText('当前对话还没有压缩摘要。')).toBeVisible()
  } finally {
    release()
  }
  await act(async () => { await sent })
  expect(screen.queryByRole('heading', { name: /验收交接/ })).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: '复制 Markdown' })).toBeDisabled()
  expect(requests).toEqual(['s1', 's1', 's1', 's2'])
})

it('keeps file state across tab switching and collapse; closing does not send requests', async () => {
  const fetchSpy = vi.spyOn(globalThis, 'fetch')
  openWorkspacePath('alice', 'download', 'a.md', 'a.md')
  openWorkspaceJobs('alice')
  const app = render(<WorkspaceLayout user="alice" sessionId="s1"><textarea aria-label="chat draft" /></WorkspaceLayout>)
  fireEvent.change(screen.getByLabelText('chat draft'), { target: { value: 'keep draft' } })
  fireEvent.click(screen.getByRole('tab', { name: 'a.md' }))
  fireEvent.change(await screen.findByLabelText('Preview a.md'), { target: { value: 'keep preview state' } })
  fireEvent.click(screen.getByRole('tab', { name: 'Shell 后台任务' }))
  fireEvent.click(screen.getByRole('tab', { name: 'a.md' }))
  expect(screen.getByLabelText('Preview a.md')).toHaveValue('keep preview state')
  fireEvent.click(screen.getByRole('button', { name: '收起工作面板' }))
  expect(screen.queryByRole('tab')).not.toBeInTheDocument()
  act(() => openWorkspaceJobs('alice'))
  fireEvent.click(screen.getByRole('tab', { name: 'a.md' }))
  expect(screen.getByLabelText('Preview a.md')).toHaveValue('keep preview state')
  expect(screen.getByLabelText('chat draft')).toHaveValue('keep draft')
  fireEvent.click(screen.getByRole('button', { name: '关闭标签 Shell 后台任务' }))
  expect(fetchSpy).not.toHaveBeenCalled()
  app.rerender(<WorkspaceLayout user="bob" sessionId="s2"><span>Other user</span></WorkspaceLayout>)
  expect(screen.queryByRole('tab')).not.toBeInTheDocument()
  expect(screen.queryByLabelText('Preview a.md')).not.toBeInTheDocument()
})

it('supports keyboard tab selection, pinning, resize limits, and responsive fullscreen', () => {
  openWorkspacePath('alice', 'download', 'a.md', 'a.md')
  openWorkspaceJobs('alice')
  render(<WorkspaceLayout user="alice" sessionId="s1"><span>Chat</span></WorkspaceLayout>)
  fireEvent.keyDown(screen.getByRole('tab', { name: 'Shell 后台任务' }), { key: 'Home' })
  expect(screen.getByRole('tab', { name: 'a.md' })).toHaveAttribute('aria-selected', 'true')
  fireEvent.click(screen.getByRole('button', { name: '固定标签 Shell 后台任务' }))
  expect(screen.getAllByRole('tab')[0]).toHaveTextContent('Shell 后台任务')
  fireEvent.keyDown(screen.getByRole('separator'), { key: 'End' })
  expect(screen.getByRole('separator')).toHaveAttribute('aria-valuenow', '760')
  const zoom = screen.getByRole('button', { name: '最大化面板' })
  fireEvent.click(zoom)
  expect(screen.getByRole('dialog', { name: '工作面板' })).toHaveAttribute('aria-modal', 'true')
  expect(screen.getByRole('button', { name: '还原面板' })).toBe(zoom)
  expect(zoom).toHaveAttribute('data-icon-playing', 'true')
  expect(zoom.querySelector('.ki-min-tr')).not.toBeNull()
  fireEvent.click(zoom)
  expect(screen.getByRole('complementary', { name: '工作面板' })).toBeVisible()
  expect(screen.getByRole('button', { name: '最大化面板' })).toBe(zoom)
  expect(zoom.querySelector('.ki-max-tr')).not.toBeNull()
  fireEvent.click(zoom)
  fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
})

it('opens validated shell results only on an explicit click', () => {
  const job_id = `job_${'b'.repeat(32)}`
  expect(shellJobId({ result: JSON.stringify({ data: { job_id } }) })).toBe(job_id)
  expect(shellJobId({ job_id: '../../private' })).toBeUndefined()
  expect(shellJobId('x'.repeat(200_001))).toBeUndefined()
  const view = render(<ShellJobLink user="alice" sessionId="s1" name="file" result={{ job_id }} />)
  expect(screen.queryByRole('button')).not.toBeInTheDocument()
  view.rerender(<ShellJobLink user="alice" sessionId="s1" name="shell" result={{ status: 'running', job_id }} />)
  expect(useWorkspaceStore.getState().users.alice).toBeUndefined()
  fireEvent.click(screen.getByRole('button', { name: '查看后台任务' }))
  expect(useWorkspaceStore.getState().users.alice.tabs[0]).toMatchObject({ type: 'job', jobId: job_id, sessionId: 's1', source: 'web' })
  expect(within(view.container).getAllByRole('button')).toHaveLength(1)
})
