import { fireEvent, render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { TaskPlanBubble } from './TaskPlanBubble'

describe('TaskPlanBubble', () => {
  it('展示待批准计划并触发三个操作', () => {
    const onReject = vi.fn()
    const onModify = vi.fn()
    const onApprove = vi.fn()
    render(<TaskPlanBubble
      title="测试任务计划"
      status="pending"
      autoAccept={false}
      steps={[{ id: 'step_1', title: '获取当前时间', status: 'pending' }, { id: 'step_2', title: '检查目录', description: '检查本地目录的执行结果。', dependency: 'step_1', status: 'pending' }]}
      onReject={onReject}
      onModify={onModify}
      onApprove={onApprove}
    />)
    expect(screen.getByText('等待批准')).toBeInTheDocument()
    expect(screen.getByText('2 步')).toBeInTheDocument()
    expect(screen.getByText('依赖 step_1')).not.toBeVisible()
    expect(screen.getByText('检查本地目录的执行结果。')).not.toBeVisible()
    fireEvent.click(screen.getByText('检查目录'))
    expect(screen.getByText('依赖 step_1')).toBeVisible()
    expect(screen.getByText('检查本地目录的执行结果。')).toBeVisible()
    expect(screen.queryByText(/^step_\d+$/)).not.toBeInTheDocument()
    expect(screen.queryByText('已创建任务计划，请确认后执行以下步骤')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /拒绝/ }))
    fireEvent.click(screen.getByRole('button', { name: /修改/ }))
    fireEvent.click(screen.getByRole('button', { name: /批准执行/ }))
    expect(onReject).toHaveBeenCalledOnce()
    expect(onModify).toHaveBeenCalledOnce()
    expect(onApprove).toHaveBeenCalledOnce()
  })

  it('运行状态显示当前进度，暂停前先弹出应用内确认', () => {
    const onPause = vi.fn()
    render(<TaskPlanBubble title="运行计划" status="running" steps={[{ id: 'step_1', title: '完成项', status: 'completed' }, { id: 'step_2', title: '执行项', status: 'running' }]} onPause={onPause} />)
    expect(screen.getByText('执行进度 1/2')).toBeInTheDocument()
    expect(screen.getByText('50%')).toBeInTheDocument()
    expect(screen.getByText('执行项')).toBeVisible()
    expect(screen.queryByText('正在执行：执行项')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /停止任务/ })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /暂停任务/ }))
    expect(onPause).not.toHaveBeenCalled()

    const dialog = screen.getByRole('alertdialog', { name: '暂停任务？' })
    fireEvent.click(within(dialog).getByRole('button', { name: '继续执行' }))
    expect(onPause).not.toHaveBeenCalled()
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /暂停任务/ }))
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: '暂停任务' }))
    expect(onPause).toHaveBeenCalledOnce()
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
  })

  it('待批准卡片只显示服务端实际设置的超时，不由浏览器批准', () => {
    const deadline = new Date('2026-12-06T01:30:00Z')
    const onApprove = vi.fn()
    const props = { title: '审批超时验收', status: 'pending' as const, steps: [], onApprove }
    const { container, rerender } = render(<TaskPlanBubble {...props} />)
    expect(container.querySelector('time')).toBeNull()
    rerender(<TaskPlanBubble {...props} approvalDeadline={deadline.getTime() / 1000} />)
    expect(container.querySelector('time')).toHaveAttribute('datetime', deadline.toISOString())
    expect(screen.getByRole('button', { name: '拒绝' })).toBeInTheDocument()
    expect(onApprove).not.toHaveBeenCalled()
  })

  it('长计划保留全部步骤和卡片内的暂停入口', () => {
    render(<TaskPlanBubble
      title="长计划"
      status="running"
      steps={Array.from({ length: 12 }, (_, index) => ({
        id: `step_${index + 1}`,
        title: `步骤 ${index + 1}`,
        status: index < 10 ? 'completed' : index === 10 ? 'running' : 'pending',
      }))}
    />)

    const plan = screen.getByRole('region', { name: '任务计划：长计划' })
    const stepList = screen.getByRole('list', { name: '任务计划步骤' })
    expect(plan.contains(stepList)).toBe(true)
    expect(screen.getAllByRole('listitem')).toHaveLength(12)
    expect(plan.contains(screen.getByRole('button', { name: /暂停任务/ }))).toBe(true)
  })

  it('长标题和描述保留原文，折叠再展开后仍能批准计划', () => {
    const title = `计划标题\n${'连续长路径/workspace/project/'.repeat(80)}\n标题末尾`
    const description = `计划描述\n${'需逐项执行并保留完整说明。\n'.repeat(100)}描述末尾`
    const onApprove = vi.fn()
    const props = { title, description, status: 'pending' as const, steps: [], onApprove }
    const { container, rerender } = render(<TaskPlanBubble {...props} />)

    expect(screen.getByRole('heading', { level: 3 }).textContent).toBe(title)
    expect(container.querySelector('p')?.textContent).toBe(description)

    rerender(<TaskPlanBubble {...props} collapsed />)
    expect(screen.getByRole('heading', { level: 3 }).textContent).toBe(title)
    expect(container.querySelector('p')).toBeNull()
    expect(screen.queryByRole('button', { name: '批准执行' })).not.toBeInTheDocument()

    rerender(<TaskPlanBubble {...props} />)
    expect(container.querySelector('p')?.textContent).toBe(description)
    fireEvent.click(screen.getByRole('button', { name: '批准执行' }))
    expect(onApprove).toHaveBeenCalledOnce()
  })

  it('暂停后允许修改并继续执行剩余步骤', () => {
    const onModify = vi.fn()
    const onRetry = vi.fn()
    render(<TaskPlanBubble
      title="暂停计划"
      status="paused"
      steps={[{ id: 'step_1', title: '完成项', status: 'completed' }, { id: 'step_2', title: '待执行项', status: 'pending' }]}
      onModify={onModify}
      onRetry={onRetry}
    />)
    expect(screen.getByText('任务计划已暂停。修改计划后可继续执行剩余步骤。')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '修改计划' }))
    fireEvent.click(screen.getByRole('button', { name: '继续执行' }))
    expect(onModify).toHaveBeenCalledOnce()
    expect(onRetry).toHaveBeenCalledOnce()
  })

  it('暂停或失败计划优先重试具体失败步骤', () => {
    const onRetry = vi.fn()
    const onRetryStep = vi.fn()
    render(<TaskPlanBubble
      title="失败计划"
      status="paused"
      steps={[{ id: 'step_1', title: '失败项', status: 'failed' }, { id: 'step_2', title: '待执行项', status: 'pending' }]}
      onRetry={onRetry}
      onRetryStep={onRetryStep}
    />)
    fireEvent.click(screen.getByRole('button', { name: '重试步骤' }))
    expect(onRetryStep).toHaveBeenCalledWith('step_1')
    expect(onRetry).not.toHaveBeenCalled()
    expect(screen.queryByRole('button', { name: '继续执行' })).not.toBeInTheDocument()
    expect(screen.getByText('任务计划已暂停。重试会先重置失败步骤；是否自动继续由“修正后自动激活”配置决定。')).toBeInTheDocument()
  })

  it('重试完成后显示后端返回的激活结果', () => {
    render(<TaskPlanBubble
      title="失败计划"
      status="approved"
      activationNotice="失败步骤已重置，计划已自动恢复执行。"
      steps={[{ id: 'step_1', title: '待重试项', status: 'pending' }]}
    />)
    expect(screen.getByText('失败步骤已重置，计划已自动恢复执行。')).toBeInTheDocument()
  })
})
