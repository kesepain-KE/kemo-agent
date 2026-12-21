import { SelectionPill } from '../components/SelectionPill'
import { CountUp } from '../components/MetricMotion'
import { fmtRelative } from './shared.js'
import { t as tr } from '../i18n'
import type { TasksResponse } from '../types/api'
import { ReferenceIcon } from '../components/KemoIcon'

export function TaskHeader({ tasks, tab, select, create, refresh }: {
  tasks: TasksResponse; tab: string; select: (tab: string) => void; create: () => void; refresh: () => void
}) {
  const { summary } = tasks
  const tabs = [
    { key: 'plans', label: '任务计划', count: summary.active_plans + summary.waiting_plans },
    { key: 'cron', label: '定时任务', count: tasks.cron_tasks.length },
    { key: 'exec', label: '执行记录', count: tasks.executions.length },
  ]
  const failures = tasks.executions.filter(item => ['failed', 'timed_out', 'error'].includes(item.status)).length
  const nextRun = tasks.cron_tasks.reduce<string | undefined>((first, task) => {
    const time = task.status === 'retry_wait' ? task.retry_at : task.status === 'enabled' ? task.next_run_at : undefined
    return time && Number.isFinite(Date.parse(time)) && (!first || Date.parse(time) < Date.parse(first)) ? time : first
  }, undefined)
  const stats = [
    { label: '执行中计划', value: summary.active_plans, icon: 'play', color: 'var(--accent-text)', foot: '正在推进步骤' },
    { label: '等待计划', value: summary.waiting_plans, icon: 'clock', foot: '待确认或待开始' },
    { label: '失败', value: failures, icon: 'history', color: failures ? 'var(--danger)' : undefined, foot: '执行记录' },
    { label: '下次', value: nextRun ? fmtRelative(nextRun) : '—', icon: 'tasks', foot: '定时任务' },
  ]
  return <>
    <div className="page-head"><div className="page-head-copy"><h1 className="page-title">{tr('任务中枢')}</h1></div>
      <div className="page-head-actions">
        <button className="btn btn-outline" onClick={refresh}><ReferenceIcon name="refresh" small />{tr('刷新')}</button>
        <button className="btn btn-primary" onClick={create}><ReferenceIcon name="plus" small />{tr('创建定时任务')}</button>
      </div></div>
    <div className="stat-row">{stats.map(item => <div className="stat" key={item.icon}>
      <div className="stat-label"><ReferenceIcon name={item.icon} small />{tr(item.label)}</div>
      <div className="stat-value" style={{ color: item.color, fontSize: typeof item.value === "string" ? "var(--t-lg)" : undefined }}>{typeof item.value === 'number' ? <CountUp value={item.value} /> : item.value}</div><div className="stat-foot">{tr(item.foot)}</div>
    </div>)}</div>
    <div className="tabs pill-host"><SelectionPill value={tab} />{tabs.map(item => <button key={item.key} aria-pressed={tab === item.key}
      className={tab === item.key ? 'tab is-active' : 'tab'} onClick={() => select(item.key)}>
      {tr(item.label)}<span className="tab-count">{item.count}</span></button>)}</div>
  </>
}
