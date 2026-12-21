import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { beforeAll, beforeEach, expect, it, vi } from 'vitest'
import { useWorkspaceStore } from '../../store/workspace'
import { server } from '../../test/server'
import { WorkspaceLauncher, WorkspaceLayout } from './WorkspaceLayout'

beforeEach(() => useWorkspaceStore.setState({ users: {} }))
beforeAll(() => {
  HTMLDialogElement.prototype.showModal ??= function () { this.setAttribute('open', '') }
  HTMLDialogElement.prototype.close ??= function () { this.removeAttribute('open') }
})

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}><WorkspaceLauncher user="alice" />
    <WorkspaceLayout user="alice" sessionId="chat-alpha"><span>Chat</span></WorkspaceLayout></QueryClientProvider>)
}

it('uses the cross-chat task link, and a hidden or closed tab does not keep polling or cancel', async () => {
  let listCalls = 0
  let cancelCalls = 0
  const details: URLSearchParams[] = []
  server.use(
    http.get('/api/users/alice/store/tasks', () => {
      listCalls++
      return HttpResponse.json({
        queue_active: true,
        tasks: [{
          store_task_id: 'store-entry', package_id: 'garden', name: '园艺记事', action: 'install', status: 'installing',
          created_at: '2026-12-08T09:00:00Z', source: 'store', session_id: 'store-alice', agent_task_id: 'agent-1',
          agent_name: 'capability_installer', execution_live: true, can_cancel: true,
        }],
      })
    }),
    http.get('/api/users/alice/workspace/agents/agent-1', ({ request }) => {
      details.push(new URL(request.url).searchParams)
      return HttpResponse.json({ task: {
        id: 'agent-1', agent: 'capability_installer', session_id: 'store-alice', source: 'store',
        status: 'completed', finished_at: '2026-12-08T09:02:00Z', created_at: '2026-12-08T09:00:00Z', events: [],
      } })
    }),
    http.post('/api/users/alice/store/tasks/store-entry/cancel', () => { cancelCalls++; return HttpResponse.json({ ok: true }) }),
  )
  mount()
  fireEvent.click(screen.getByRole('button', { name: '工作面板' }))
  fireEvent.click(screen.getByRole('button', { name: '能力安装任务' }))
  const view = await screen.findByRole('button', { name: '查看执行' })
  fireEvent.click(view)
  await waitFor(() => expect(details[0]?.get('source')).toBe('store'))
  expect(details[0]?.get('session_id')).toBe('store-alice')
  const count = listCalls
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 2200)) })
  expect(listCalls).toBe(count)
  fireEvent.click(screen.getByRole('button', { name: '关闭标签 能力安装任务' }))
  expect(screen.queryByRole('tab', { name: '能力安装任务' })).not.toBeInTheDocument()
  expect(cancelCalls).toBe(0)
}, 7500)

it('opens a fresh questionnaire instead of replaying an old submission', async () => {
  const task = { package_id: 'garden', action: 'install', status: 'rolled_back', created_at: '2026-12-08T09:00:00Z' }
  const queued = vi.fn()
  server.use(http.get('/api/users/alice/store/tasks', () => HttpResponse.json({
    queue_active: false,
    tasks: [
      { ...task, store_task_id: 'survey', name: '带问卷任务', can_retry: false, retry_requires_confirmation: true },
      { ...task, store_task_id: 'plain', name: '无问卷任务', can_retry: true, retry_requires_confirmation: false },
      { ...task, store_task_id: 'unknown', name: '结果未知任务', status: 'interrupted_unknown' },
    ],
  })), http.post('/api/users/alice/store/tasks/survey/preview-retry', () => HttpResponse.json({
    preview_id: 'fresh-preview', action: 'install', name: '带问卷任务', install_scope: 'user',
    secret_questions_schema: { type: 'object', required: ['key'], properties: { key: { title: '新密钥', 'x-ui': 'secret' } } },
  })), http.post('/api/users/alice/store/tasks', async ({ request }) => {
    queued(await request.json())
    return HttpResponse.json({ store_task_id: 'new-attempt' })
  }))
  mount()
  fireEvent.click(screen.getByRole('button', { name: '工作面板' }))
  fireEvent.click(screen.getByRole('button', { name: '能力安装任务' }))
  const pane = within(await screen.findByRole('tabpanel', { name: '能力安装任务' }))
  expect(await pane.findByText('不会复用上次的问卷答案。')).toBeVisible()
  const [survey, plain, unknown] = pane.getAllByRole('article').map(card => within(card))
  expect(survey.queryByRole('button', { name: '重试' })).not.toBeInTheDocument()
  expect(plain.getByRole('button', { name: '重试' })).toBeEnabled()
  expect(unknown.queryByRole('button', { name: '重试' })).not.toBeInTheDocument()
  expect(unknown.queryByRole('button', { name: '重新预览' })).not.toBeInTheDocument()
  fireEvent.click(survey.getByRole('button', { name: '重新预览' }))
  const dialog = within(await screen.findByRole('dialog'))
  const secret = dialog.getByLabelText(/新密钥/)
  expect(secret).toHaveValue('')
  fireEvent.change(secret, { target: { value: 'new-fixture-key' } })
  fireEvent.click(dialog.getByRole('button', { name: '确认并加入安装队列' }))
  await waitFor(() => expect(queued).toHaveBeenCalledWith(expect.objectContaining({
    preview_id: 'fresh-preview', secret_answers: { key: 'new-fixture-key' },
  })))
  expect(await pane.findByText('已加入安装队列，可查看实时进度。')).toBeVisible()
})

it('clears one terminal record or all successful records after confirmation', async () => {
  const base = '/api/users/alice/store/tasks'
  const row = { package_id: 'garden', action: 'install', created_at: '2026-12-08T09:00:00Z' }
  let tasks = [
    { ...row, store_task_id: 'first', name: '先前安装', status: 'succeeded', can_clear: true },
    { ...row, store_task_id: 'second', name: '这次安装', status: 'succeeded', can_clear: true },
    { ...row, store_task_id: 'running', name: '运行任务', status: 'installing', can_clear: false, can_cancel: true },
  ]
  const cleared = vi.fn()
  server.use(
    http.get(base, () => HttpResponse.json({ tasks, queue_active: true, has_successful_records: tasks.some(row => row.status === 'succeeded') })),
    http.delete(base + '/first', () => {
      cleared('first'); tasks = tasks.filter(row => row.store_task_id !== 'first')
      return HttpResponse.json({ ok: true })
    }),
    http.delete(base + '/succeeded', () => {
      cleared('succeeded'); tasks = tasks.filter(row => row.status !== 'succeeded')
      return HttpResponse.json({ ok: true, cleared: 1 })
    }),
  )
  mount()
  fireEvent.click(screen.getByRole('button', { name: '工作面板' }))
  fireEvent.click(screen.getByRole('button', { name: '能力安装任务' }))
  const pane = within(await screen.findByRole('tabpanel', { name: '能力安装任务' }))
  const [first, , running] = (await pane.findAllByRole('article')).map(card => within(card))
  expect(running.queryByRole('button', { name: '清除记录' })).not.toBeInTheDocument()
  fireEvent.click(first.getByRole('button', { name: '清除记录' }))
  expect(cleared).not.toHaveBeenCalled()
  fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: '确认' }))
  await waitFor(() => expect(pane.queryByText('先前安装')).not.toBeInTheDocument())
  fireEvent.click(pane.getByRole('button', { name: '清除成功记录' }))
  fireEvent.click(within(await screen.findByRole('alertdialog', { name: '清除成功记录？' })).getByRole('button', { name: '确认' }))
  await waitFor(() => expect(pane.queryByText('这次安装')).not.toBeInTheDocument())
  expect(pane.getByText('运行任务')).toBeVisible()
  expect(cleared.mock.calls).toEqual([['first'], ['succeeded']])
})

it('uses the existing module inventory and config form without discarding a draft implicitly', async () => {
  const route = '/api/users/alice/module-workspaces/expand'
  const module = {
    key: 'global:sample', kind: 'expand', scope: 'global', module: 'sample', title: '测试模块',
    description: '隔离测试', health: '正常', valid: true, enabled: true, active_for_main_agent: true,
    error: '', ui_error: '', ui_revision: '1', authorization_revision: '1', permission_revision: '1',
    default_page: 'overview', requested_permissions: ['module.status.read'], granted_permissions: [], actions: [],
    pages: [
      { id: 'overview', label: '总览', type: 'builtin', view: 'overview' },
      { id: 'panel', label: '通用配置', type: 'panel' },
      { id: 'console', label: '专属控制台', type: 'web', permissions: ['module.status.read'] },
    ],
  }
  let opened = 0
  server.use(
    http.get(route, () => HttpResponse.json({ user: 'alice', kind: 'expand', items: [module],
      summary: { total: 1, enabled: 1, invalid: 0, injected_tokens: 0 }, registry_revision: '1' })),
    http.get(route + '/global/sample/panel', () => HttpResponse.json({
      user: 'alice', scope: 'global', module: 'sample', panel_error: '', config_revision: '1',
      panel: { schema_version: 1, title: '测试配置', containers: [{
        kind: 'config', title: '连接配置', width: 'full', height: 'h1', values: 'module/values.json',
        presets: [], current_values: { host: 'before' }, fields: [{ key: 'host', label: '主机', type: 'string' }],
      }] },
    })),
    http.post(route + '/global/sample/instances', () => { opened++; return HttpResponse.json({}) }),
  )
  mount()
  fireEvent.click(screen.getByRole('button', { name: '工作面板' }))
  fireEvent.click(screen.getByRole('button', { name: '模块操控台' }))
  const pane = within(await screen.findByRole('tabpanel', { name: '模块操控台' }))
  const option = await pane.findByRole('option', { name: '测试模块 · 全局' })
  fireEvent.keyDown(option, { key: 'Escape' })
  expect(screen.getByRole('tabpanel', { name: '模块操控台' })).toBeVisible()
  expect(pane.queryByRole('button', { name: '折叠类型选择' })).not.toBeInTheDocument()
  fireEvent.change(pane.getByRole('combobox', { name: '模块' }), { target: { value: 'global:sample' } })
  fireEvent.change(pane.getByRole('combobox', { name: '模块功能' }), { target: { value: 'console' } })
  expect(await pane.findByRole('button', { name: '审查并授权' })).toBeVisible()
  expect(opened).toBe(0)
  fireEvent.change(pane.getByRole('combobox', { name: '模块功能' }), { target: { value: 'panel' } })
  const editor = await pane.findByRole('textbox', { name: '主机' })
  fireEvent.change(editor, { target: { value: 'unsaved' } })
  const toggle = pane.getByRole('button', { name: '折叠类型选择' })
  expect(toggle).toHaveAttribute('aria-expanded', 'true')
  fireEvent.click(toggle)
  expect(pane.getByRole('button', { name: '展开类型选择' })).toBe(toggle)
  expect(toggle).toHaveAttribute('aria-expanded', 'false')
  expect(pane.queryByRole('combobox', { name: '类型' })).not.toBeInTheDocument()
  expect(pane.getByText('拓展 · 测试模块 · 通用配置')).toBeVisible()
  expect(pane.getByRole('textbox', { name: '主机' })).toBe(editor)
  fireEvent.click(screen.getByRole('tab', { name: '草稿本' }))
  fireEvent.click(screen.getByRole('tab', { name: '模块操控台' }))
  expect(pane.getByRole('button', { name: '展开类型选择' })).toBe(toggle)
  fireEvent.click(toggle)
  expect(pane.getByRole('combobox', { name: '模块' })).toHaveValue('global:sample')
  expect(pane.getByRole('combobox', { name: '模块功能' })).toHaveValue('panel')
  expect(editor).toHaveValue('unsaved')
  fireEvent.click(screen.getByRole('button', { name: '关闭标签 模块操控台' }))
  const dialog = await screen.findByRole('alertdialog')
  fireEvent.click(within(dialog).getByRole('button', { name: '放弃并继续' }))
  expect(screen.queryByRole('tab', { name: '模块操控台' })).not.toBeInTheDocument()
  expect(opened).toBe(0)
})
