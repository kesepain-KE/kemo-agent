import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { getRunTodo, type TodoBoard } from '../api/todo'
import { RunTodoCard, useRunTodo } from './RunTodoCard'

vi.mock('../api/todo', () => ({ getRunTodo: vi.fn() }))

function board(overrides: Partial<TodoBoard> = {}): TodoBoard {
  return {
    run_id: 'run_1', integration_id: 'integration_1', goal: '构建并验收',
    goal_revision: 1, revision: 3, mode: 'strict', needs_review: false,
    finished: true, run_status: 'limited', gate_reason: 'todo_incomplete',
    waiting_for_guidance: false, end_reason: null,
    items: Array.from({ length: 24 }, (_, index) => ({
      id: String(index), title: `任务 ${index + 1}`, required: true,
      status: index === 0 ? 'completed' : index === 1 ? 'blocked' : 'pending',
      reason: index === 1 ? '等待用户提供材料' : '',
      verification: index === 0 ? 'passed' : 'unverified',
      evidence: index === 0 ? [{ tool: 'shell', check: 'smoke', call_id: 'callid_smoke',
        seq: 3, execution_id: 'exec_smoke', exit_code: 0 }] : [],
    })),
    ...overrides,
  }
}

describe('Run Todo', () => {
  beforeEach(() => vi.mocked(getRunTodo).mockReset())

  it('步骤、进度环和终态联动，不能把步骤全勾当作严格验收完成', () => {
    const initial = board()
    const { rerender } = render(<RunTodoCard board={initial} error={false} />)
    const card = screen.getByRole('region', { name: 'Todo 清单' })
    const ring = card.querySelector('circle[stroke-dashoffset]')!
    expect(Number(ring.getAttribute('stroke-dashoffset'))).toBeCloseTo(100 - 100 / 24)
    const full = board({ items: initial.items.slice(0, 1) })
    rerender(<RunTodoCard board={full} error={false} />)
    expect(ring).toHaveAttribute('stroke-dashoffset', '0')
    expect(card).not.toHaveAttribute('data-complete')
    rerender(<RunTodoCard board={{ ...full, run_status: 'completed', gate_reason: null }} error={false} />)
    expect(card).toHaveAttribute('data-complete', 'true')
  })

  it('expands any step to show blockers or evidence inside the collapsible list', () => {
    render(<RunTodoCard board={board()} error={false} />)
    const region = screen.getByRole('region', { name: 'Todo 清单' })
    expect(within(region).getByText('1/24')).toBeVisible()
    expect(within(region).getByText('受限结束')).toBeVisible()
    expect(within(region).getByText('Todo 仍未完成。')).toBeVisible()
    const steps = within(region).getByRole('region', { name: 'Todo 步骤' })
    expect(within(steps).getByRole('list', { name: 'Todo 事项' }).children).toHaveLength(24)
    expect(within(steps).getByText('等待用户提供材料')).not.toBeVisible()
    fireEvent.click(within(steps).getByText('任务 2'))
    expect(within(steps).getByText('等待用户提供材料')).toBeVisible()
    fireEvent.click(within(steps).getByText('任务 24'))
    expect(within(steps).getByText('任务 24').closest('details')).toHaveAttribute('open')
    fireEvent.click(within(steps).getByText('任务 1'))
    expect(within(region).getByText('#3 · callid_smoke')).toBeVisible()
    const collapse = within(region).getByRole('button', { name: '收起 Todo 清单' })
    fireEvent.click(collapse)
    expect(collapse).toHaveAttribute('aria-expanded', 'false')
    expect(within(region).queryByRole('list')).toBeNull()
    expect(within(region).getByText('1/24')).toBeVisible()
  })

  it('distinguishes assisted completion from verified evidence', () => {
    const todo = board({ mode: 'assisted' })
    todo.items[0] = { ...todo.items[0], verification: 'unverified', evidence: [] }
    render(<RunTodoCard board={todo} error={false} />)
    fireEvent.click(screen.getByText('任务 1'))
    const completed = within(screen.getByText('任务 1').closest('li')!)
    expect(completed.getByText('已标记完成，未做客观验收')).toBeVisible()
    expect(completed.queryByText('暂无验收证据')).not.toBeInTheDocument()
  })

  it('shows the waiting state, then the explicit stop reason without marking open steps complete', () => {
    const { rerender } = render(<RunTodoCard board={board({
      finished: false, run_status: 'waiting', waiting_for_guidance: true,
    })} error={false} />)
    expect(screen.getByRole('status')).toHaveTextContent('等待引导')
    rerender(<RunTodoCard board={board({
      gate_reason: 'todo_ended', end_reason: '外部依赖不可用',
    })} error={false} />)
    expect(screen.getByText('结束原因：外部依赖不可用')).toBeVisible()
    expect(screen.getByText('1/24')).toBeVisible()
    expect(screen.queryByText('等待引导')).not.toBeInTheDocument()
  })

  it.each([
    ['limited', 'no_progress_limit', '多次纠偏后仍无进展，本轮已结束。'],
    ['failed', 'run_retry_exhausted', '重试次数已用完，未完成步骤仍保留。'],
    ['partial', 'completion_deadline', '依赖未能正常收尾，本轮未成功完成。'],
  ])('shows the reason for %s while preserving the progress count', (run_status, gate_reason, message) => {
    render(<RunTodoCard board={board({ run_status, gate_reason })} error={false} />)
    const notice = screen.getByText(message)
    expect(notice).toBeVisible()
    expect(notice.closest('header')).not.toBeNull()
    expect(screen.getByText('1/24')).toBeVisible()
  })

  it('does not display a cached board for a new run or a different session', async () => {
    vi.mocked(getRunTodo).mockImplementation(async (_, session) => ({
      board: session === 's1' ? board() : null,
    }))
    const client = new QueryClient()
    function Harness({ session, active }: { session: string; active: string }) {
      const snapshot = useRunTodo('alice', session, Boolean(active), active, 0)
      return snapshot.board && <RunTodoCard {...snapshot} />
    }
    const mount = (session: string, active = '') => <QueryClientProvider client={client}>
      <Harness session={session} active={active} />
    </QueryClientProvider>
    const view = render(mount('s1'))
    expect(await screen.findByText('构建并验收')).toBeVisible()
    view.rerender(mount('s1', 'run_2'))
    expect(screen.queryByRole('region', { name: 'Todo 清单' })).toBeNull()
    view.rerender(mount('s2'))
    expect(screen.queryByRole('region', { name: 'Todo 清单' })).toBeNull()
  })
})
