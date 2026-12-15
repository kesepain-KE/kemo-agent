import { t as tr, useLanguage } from '../i18n'
import { useState } from 'react'
import { Check, CheckCircle2, Circle, Info, Pause, Pencil, Play, RotateCcw, X, XCircle } from 'lucide-react'
import { KemoIcon } from './KemoIcon'
import type { PlanStepSummary, PlanSummary } from '../types/api'
import { GlobalConfirmDialog } from './GlobalConfirmDialog'
import styles from './TaskPlanBubble.module.css'

export type TaskPlanStatus = 'pending' | 'approved' | 'paused' | 'running' | 'completed' | 'failed' | 'rejected' | 'cancelled'
export type TaskStepStatus = 'pending' | 'running' | 'paused' | 'completed' | 'failed' | 'skipped' | 'cancelled'

export interface TaskPlanStep { id: string; title: string; description?: string; dependency?: string | null; status?: TaskStepStatus }
export interface TaskPlanBubbleProps {
  title: string
  description?: string
  status: TaskPlanStatus
  steps: TaskPlanStep[]
  autoAccept?: boolean
  approvalDeadline?: number
  collapsed?: boolean
  className?: string
  onToggleCollapse?: () => void
  onReject?: () => void
  onModify?: () => void
  onApprove?: () => void
  onPause?: () => void
  onRetry?: () => void
  onRetryStep?: (stepId: string) => void
  activationNotice?: string
  startBlockedNotice?: string
}

const planLabels: Record<TaskPlanStatus, string> = { pending: tr('等待批准'), approved: '已批准', paused: '已暂停', running: '执行中', completed: '已完成', failed: '执行失败', rejected: tr('已拒绝'), cancelled: '已取消' }
const stepLabels: Record<TaskStepStatus, string> = { pending: tr('等待执行'), running: tr('正在执行'), paused: '已暂停', completed: '已完成', failed: '执行失败', skipped: '已跳过', cancelled: '已取消' }
function cx(...names: Array<string | false | null | undefined>) { return names.filter(Boolean).join(' ') }
function icon(status: TaskStepStatus) {
  if (status === 'running') return <KemoIcon name="spinner" />
  if (status === 'paused') return <Pause size={16} />
  if (status === 'completed') return <Check size={16} />
  if (status === 'failed' || status === 'cancelled') return <X size={16} />
  if (status === 'skipped') return <Circle size={9} />
  return null
}
function notice(status: TaskPlanStatus, autoAccept: boolean, current?: TaskPlanStep, retryable?: TaskPlanStep) {
  if (status === 'pending') return autoAccept ? tr('批准后自动开始执行。') : tr('请批准计划后开始执行。')
  if (status === 'paused') return retryable
    ? autoAccept
      ? tr('任务计划已暂停。重试失败步骤后将按 auto_accept 自动恢复执行。')
      : tr('任务计划已暂停。重试会先重置失败步骤；是否自动继续由“修正后自动激活”配置决定。')
    : tr('任务计划已暂停。修改计划后可继续执行剩余步骤。')
  if (status === 'completed') return tr('任务计划中的全部步骤均已执行完成。')
  if (status === 'failed') return retryable
    ? autoAccept
      ? `步骤“${retryable.title}”执行失败；重试后将按 auto_accept 自动恢复执行。`
      : `步骤“${retryable.title}”执行失败；重试后是否自动继续由“修正后自动激活”配置决定。`
    : current ? `步骤“${current.title}”执行失败，请检查执行结果。` : tr('任务执行失败，请检查任务日志。')
  if (status === 'rejected' || status === 'cancelled') return tr('该任务计划已停止，不会继续执行。')
  return tr('任务计划已批准，等待运行时执行。')
}

export function TaskPlanBubble({ title, description = '', status, steps, autoAccept = false, approvalDeadline, collapsed = false, className, onToggleCollapse, onReject, onModify, onApprove, onPause, onRetry, onRetryStep, activationNotice, startBlockedNotice }: TaskPlanBubbleProps) {
  const language = useLanguage()
  const [confirmPause, setConfirmPause] = useState(false)
  const completed = steps.filter((step) => step.status === 'completed').length
  const current = steps.find((step) => step.status === 'running' || step.status === 'failed')
  const retryableStep = steps.find((step) => step.status === 'failed' || step.status === 'cancelled')
  const progress = steps.length ? Math.round(completed * 100 / steps.length) : 0
  const normalizedStatus: TaskPlanStatus = status === 'approved' ? 'pending' : status
  const approvalDate = status === 'pending' && approvalDeadline ? new Date(approvalDeadline * 1000) : null
  const approvalNotice = approvalDate && <time dateTime={approvalDate.toISOString()}>{tr('未答复时将于 {time} 后自动进入执行队列。', { time: approvalDate.toLocaleString(language, { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }) })}</time>
  const startNotice = (status === 'pending' || (status === 'paused' && !(retryableStep && onRetryStep)))
    ? startBlockedNotice : undefined
  return <section data-task-plan="" className={cx(styles.taskPlanBubble, styles[`planStatus_${normalizedStatus}`], collapsed && styles.collapsed, className)} aria-label={tr('任务计划：{title}', { title })}>
    <div className={styles.header}>
      <div className={styles.headerIdentity}><div className={styles.planIcon}><KemoIcon name="tasks" size={22} /></div><div className={styles.headerText}><h3 className={styles.title} title={title}>{title}</h3>{!collapsed && description && <p className={styles.description} title={description}>{description}</p>}</div></div>
      <div className={styles.headerMeta}><div className={cx(styles.statusPill, styles[`statusPill_${normalizedStatus}`])}><strong>{tr(planLabels[status])}</strong></div><div className={styles.stepCountPill}>{tr('{count} 步', { count: steps.length })}</div>{onToggleCollapse && <button type="button" className={styles.iconButton} onClick={onToggleCollapse} aria-label={collapsed ? tr('展开任务计划') : tr('折叠任务计划')} aria-expanded={!collapsed}><KemoIcon name="chevronDown" size={18} /></button>}</div>
    </div>
    {collapsed ? <div className={styles.collapsedSummary}>{status === 'running' ? <><KemoIcon name="spinner" size={17} /><span>{tr('正在执行')}{current ? `：${current.title}` : ''}</span><strong>{completed}/{steps.length}</strong></> : status === 'completed' ? <><CheckCircle2 size={17} /><span>{tr('任务计划已完成')}</span><strong>{completed}/{steps.length}</strong></> : status === 'failed' ? <><XCircle size={17} /><span>{tr('任务计划执行失败')}</span></> : <><Info size={17} /><span>{startNotice || (status === 'pending' ? tr('任务计划等待用户批准') : `任务计划${tr(planLabels[status])}`)}</span></>}</div> : <>
      {status === 'running' && <div className={styles.progressSection}><div className={styles.progressHeader}><span>{tr('执行进度')} {completed}/{steps.length}</span><strong>{progress}%</strong></div><div className={styles.progressTrack}><div className={styles.progressBar} style={{ width: `${progress}%` }} /></div></div>}
      <div className={styles.stepList} role="list" aria-label={tr('任务计划步骤')} tabIndex={0}>
        {steps.map((step, index) => {
          const stepStatus = step.status ?? 'pending'
          return <div key={step.id} role="listitem" className={cx(styles.stepRow, styles[`stepStatus_${stepStatus}`])}>
            <div className={styles.stepNumber} role="img" aria-label={tr(stepLabels[stepStatus])} title={tr(stepLabels[stepStatus])}>
              {stepStatus === 'pending' ? index + 1 : icon(stepStatus)}
            </div>
            <div className={styles.stepContent}>
              {step.description || step.dependency ? <details>
                <summary className={styles.stepTitle} title={step.title}>
                  <span>{step.title}</span><KemoIcon name="chevronDown" size={14} />
                </summary>
                {step.description && <div className={styles.stepDescription}>{step.description}</div>}
                {step.dependency && <div className={styles.dependency}>{tr('依赖')} {step.dependency}</div>}
              </details> : <div className={styles.stepTitle} title={step.title}><span>{step.title}</span></div>}
            </div>
          </div>
        })}
      </div>
      {status === 'running' ? <div className={styles.runningControls}>
        <button
          type="button"
          className={styles.pauseButton}
          onClick={() => setConfirmPause(true)}
        ><Pause size={15} />{tr('暂停任务')}</button>
      </div> : <div className={cx(styles.notice, styles[`notice_${normalizedStatus}`])}>
        <Info size={17} />
        <span className={styles.noticeCopy}>{startNotice
          ? <><span role="status">{startNotice}</span>{approvalNotice && <> {approvalNotice}</>}</>
          : approvalNotice || activationNotice || notice(status, autoAccept, current, retryableStep)}</span>
      </div>}
      {status === 'pending' && <div className={styles.actionBar}>
        <button type="button" className={cx(styles.actionButton, styles.rejectButton)} disabled={!onReject} onClick={onReject}><X size={17} />{tr('拒绝')}</button>
        <button type="button" className={cx(styles.actionButton, styles.modifyButton)} disabled={!onModify} onClick={onModify}><Pencil size={16} />{tr('修改')}</button>
        <button type="button" className={cx(styles.actionButton, styles.approveButton)} disabled={!onApprove || Boolean(startNotice)} onClick={onApprove}><Play size={17} fill="currentColor" />{tr('批准执行')}</button>
      </div>}
      {status === 'paused' && <div className={styles.actionBar}>
        <button type="button" className={cx(styles.actionButton, styles.modifyButton)} disabled={!onModify} onClick={onModify}><Pencil size={16} />{tr('修改计划')}</button>
        {retryableStep && onRetryStep ? <button type="button" className={cx(styles.actionButton, styles.approveButton)} onClick={() => onRetryStep(retryableStep.id)}><RotateCcw size={17} />{tr('重试步骤')}</button>
          : <button type="button" className={cx(styles.actionButton, styles.approveButton)} disabled={!onRetry || Boolean(startNotice)} onClick={onRetry}><Play size={17} fill="currentColor" />{tr('继续执行')}</button>}
      </div>}
      {status === 'failed' && <div className={styles.actionBar}><button type="button" className={cx(styles.actionButton, styles.modifyButton)} onClick={onModify}><Pencil size={16} />{tr('修改计划')}</button>{retryableStep && onRetryStep && <button type="button" className={cx(styles.actionButton, styles.approveButton)} onClick={() => onRetryStep(retryableStep.id)}><RotateCcw size={17} />{tr('重试步骤')}</button>}</div>}
    </>}
    <div className={styles.bottomPointer} aria-hidden="true" />
    <GlobalConfirmDialog
      open={confirmPause}
      title={tr('暂停任务？')}
      description={tr('任务将在当前步骤结束后暂停，剩余步骤会保留，可稍后继续执行。')}
      icon={<Pause size={20} />}
      tone="warning"
      confirmLabel={tr('暂停任务')}
      cancelLabel={tr('继续执行')}
      onConfirm={() => { setConfirmPause(false); onPause?.() }}
      onCancel={() => setConfirmPause(false)}
    />
  </section>
}

export function taskPlanFromSummary(plan: PlanSummary): TaskPlanBubbleProps {
  return { title: plan.title, description: plan.description || undefined, status: plan.status as TaskPlanStatus, autoAccept: plan.auto_accept, approvalDeadline: plan.approval_deadline, steps: plan.steps.map((step: PlanStepSummary) => ({ id: step.step_id, title: step.title, description: step.description || undefined, dependency: step.depends_on.join(', ') || null, status: (step.status || 'pending') as TaskStepStatus })) }
}
