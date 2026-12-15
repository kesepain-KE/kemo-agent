import { useMemo, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import * as api from '../api/client'
import { t as tr } from '../i18n'
import type { CronAttemptSummary, CronTaskSummary, PlanSummary, TasksResponse, TaskCleanupCategory } from '../types/api'
import { ReferenceIcon as Icon } from '../components/KemoIcon'
import { Doc, Empty, Meta, SearchBox, Status, usePage } from './PageParts'
import { fmtDateTime, fmtDuration, fmtRelative, mutate, Overlay, toast } from './shared.js'
import { openPlanEditor, openRevisionsDialog } from './taskDialogs.js'
import { cleanupTasks, LABELS } from './taskCleanup.js'
import { CRON_TYPE_LABEL } from './cronEditor.js'

type Execution = TasksResponse['executions'][number]
type EditCron = (id: string, reenable?: boolean) => void
type Row = { id: string; title: string; status: string; kind: string; icon: string; taskId: string; meta: ReactNode; detail: ReactNode }
const next = (t: CronTaskSummary) => t.status === 'retry_wait' ? t.retry_at : t.next_run_at
const beijing = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai', dateStyle: 'short', timeStyle: 'short' })
const retryTime = (t: CronTaskSummary) => t.status === 'retry_wait' && t.retry_at ? tr('第 {count} 次重试，预计 {time} 执行', {
  count: (t.retry_attempts ?? 0) + 1, time: beijing.format(new Date(t.retry_at)),
}) : null
const column = { display: 'flex', flexDirection: 'column', gap: 'var(--s-3)' } as const

type Filters = { search: string; kind: string; id: string; page: number }
type ListState = { filters: Filters; update: (changes: Partial<Filters>) => void }
function List({ rows, category, placeholder, filters, update }: ListState & { rows: Row[]; category: TaskCleanupCategory; placeholder: string }) {
  const { search, kind, id } = filters
  const select = (id: string) => update({ id })
  const [busy, setBusy] = useState(false)
  const filtered = rows.filter(r => (r.title + r.taskId).toLowerCase().includes(search.toLowerCase()) && (kind === 'all' || kind === r.kind))
  const { visible, pager } = usePage(filtered, filters.page, page => update({ page }))
  const active = visible.find(r => r.id === id) ?? visible[0]
  const label = tr('清理已完成的' + LABELS[category])
  return <div className="split task-hub-split"><div style={column}>
    <div className="toolbar task-cleanup-toolbar"><SearchBox value={search} placeholder={placeholder} update={q => { update({ search: q, page: 1 }) }} />
      <button className="btn btn-outline btn-sm" aria-label={label} disabled={busy} onClick={async () => {
        setBusy(true)
        try { await cleanupTasks(category, () => { update({ page: 1, id: '' }) }) } finally { setBusy(false) }
      }}><Icon name="trash" small />{tr('清理已完成')}</button>
      {category === 'executions' && <div className="segments">{[['all', '全部'], ['plan_step', '计划步骤'], ['cron', '调度']].map(([key, title]) =>
        <button key={key} className={'segment' + (kind === key ? ' is-active' : '')} onClick={() => { update({ kind: key, page: 1 }) }}>{tr(title)}</button>)}</div>}</div>
    {visible.map(r => <div key={r.id} className={'entry' + (active === r ? ' is-active' : '')} role="button" tabIndex={0} data-kind={r.kind}
      onClick={() => select(r.id)} onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); select(r.id) } }}>
      <div className={'entry-icon ' + (['enabled','completed'].includes(r.status) ? 'success' : ['failed','timed_out'].includes(r.status) ? 'warning' : r.status === 'running' ? 'accent' : '')}
        style={{ width: 30, height: 30 }}><Icon name={r.icon} small /></div>
      <div style={{ flex: 1, minWidth: 0 }}><div className="entry-title">{r.title}</div><div className="entry-meta"><Status value={r.status} />{r.meta}</div></div></div>)}
    {filtered.length ? <div className="faint" style={{ fontSize: 'var(--t-2xs)' }}>{tr('共 {count} 条 · 每页 6 条', { count: filtered.length })}</div> : <Empty title={tr('暂无匹配记录')} />}{pager}</div>
    <div>{active?.detail ?? <Empty title={tr('暂无可查看的详情')} />}</div></div>
}

function Panel({ item, subtitle, children, foot }: { item: { title: string; status: string }; subtitle?: string; children: ReactNode; foot: ReactNode }) {
  return <div className="editor-panel"><div className="editor-head"><div style={{ flex: 1, minWidth: 0 }}><div className="editor-title">{item.title}</div>
    {subtitle && <div className="faint" style={{ fontSize: 'var(--t-2xs)' }}>{subtitle}</div>}</div><Status value={item.status} /></div>
    <div className="editor-body"><div style={column}>{children}</div></div><div className="editor-foot" style={{ flexWrap: 'wrap' }}>{foot}</div></div>
}

function PlanDetail({ user, plan: p, running, enter }: { user: string; plan: PlanSummary; running: boolean; enter: (plan: PlanSummary) => void }) {
  const failed = p.steps.find(s => s.status === 'failed')
  const foot = <><button className="btn btn-ghost btn-sm" onClick={() => openRevisionsDialog(p)}><Icon name="history" small />{tr('历史版本')}</button>
    {p.status !== 'running' && <button className="btn btn-ghost btn-sm" onClick={() => openPlanEditor(p)}><Icon name="edit" small />{tr('修正计划')}</button>}
    {['pending','approved','paused','failed'].includes(p.status) && <button className="btn btn-outline btn-sm" disabled={running || (p.source || 'web') !== 'web'} onClick={() => enter(p)}><Icon name="play" small />{tr('进入对话执行')}</button>}
    <div className="spacer" />{failed && <button className="btn btn-outline btn-sm" onClick={() => void mutate(() => api.retryPlanStep(user, p.plan_id, failed.step_id, p.revision, p.session_id, p.source), tr('步骤已重试'))}>{tr('重试步骤')}</button>}
    {p.status === 'running' && <button className="btn btn-outline btn-sm" onClick={() => void mutate(() => api.commandPlan(user, p.plan_id, 'pause', p.session_id, p.source), tr('计划已暂停'))}>{tr('暂停')}</button>}
    {['running','pending','approved','paused'].includes(p.status) && <button className="btn btn-danger btn-sm" onClick={async () => {
      if (await Overlay.confirm({ title: tr('取消任务计划'), description: tr('未执行的步骤将不再继续；已完成的记录保留。'), detail: p.plan_id, confirmLabel: tr('确认取消'), tone: 'danger' }))
        await mutate(() => api.commandPlan(user, p.plan_id, 'cancel', p.session_id, p.source), tr('计划已取消'))
    }}>{tr('取消计划')}</button>}
    {p.status !== 'running' && <button className="btn btn-danger btn-sm" onClick={async () => {
      if (await Overlay.confirm({ title: tr('删除该计划'), description: tr('删除后步骤与执行记录仍会保留在执行记录视图中。'), detail: p.plan_id, confirmLabel: tr('删除计划'), tone: 'danger' }))
        await mutate(() => api.deletePlan(user, p.plan_id, p.session_id, p.source), tr('计划已删除'))
    }}><Icon name="trash" small />{tr('删除')}</button>}</>
  return <Panel item={p} subtitle={`${p.plan_id} · revision ${p.revision} · ${p.session_id}`} foot={foot}>
    {p.description && <div className="task-detail-description"><Doc content={p.description} /></div>}
    <div className="progress-track"><div className="progress-fill" style={{ width: p.progress.percent + '%' }} /></div>
    <div style={{ display: 'flex', justifyContent: 'space-between' }}><span className="tnum">{p.progress.completed} / {p.progress.total} {tr('步')} · {p.progress.percent}%</span><span>{tr(p.auto_accept ? '自动批准已开启' : '需要确认')}</span></div>
    {p.reminder && <div className="banner banner-info"><Icon name="bell" /><div>{tr('执行提醒')}<Doc content={p.reminder} /></div></div>}
    <div className="section-title"><Icon name="list" small />{tr('步骤')}</div><div className="plan-steps">{p.steps.map((step, i) =>
      <div key={step.step_id} className={'plan-step ' + (step.status === 'completed' ? 'is-done' : step.status === 'running' ? 'is-running' : step.status === 'failed' ? 'is-failed' : '')}>
        <div className="plan-step-num">{step.status === 'completed' ? <Icon name="check" small /> : i + 1}</div>
        <div className="plan-step-main"><div className="plan-step-title">{step.title}</div>{step.description && <div className="plan-step-desc"><Doc content={step.description} /></div>}
          <div className="plan-step-meta">{step.tool_name && <span className="skill-code">{step.tool_name}</span>}{step.critical && <span className="badge badge-warning">{tr('关键')}</span>}
            {!!step.depends_on?.length && <span className="step-deps">{tr('依赖')}{step.depends_on.map(d => <span key={d} className="dep-chip">{d}</span>)}</span>}
            {step.finished_at && step.started_at && <span className="faint">{fmtDuration(Date.parse(step.finished_at) - Date.parse(step.started_at))}</span>}</div>
          {!!step.error && <div className="plan-step-error">{typeof step.error === 'string' ? step.error : JSON.stringify(step.error)}</div>}</div></div>)}</div></Panel>
}

type Attempt = CronAttemptSummary & { status: string; executed_at?: string; updated_at?: string; id?: string; record_id?: string }
function Attempts({ items }: { items: Attempt[] }) {
  return <ol>{items.map(a => <li key={a.id || a.record_id || a.attempt_id}>{a.run_attempt ? tr('第 {count} 次执行', { count: a.run_attempt }) : null} <Status value={a.attempt_status || a.status} /> {fmtDateTime(a.executed_at ?? a.updated_at ?? '')}
    {a.failure_category && <code> {a.failure_category}{a.failure_code && ' / ' + a.failure_code}</code>}
    {a.next_retry_at && <div className="faint">{tr('下次重试')} {beijing.format(new Date(a.next_retry_at))}</div>}</li>)}</ol>
}

function schedule(t: CronTaskSummary) {
  const clocks = t.times?.join('、') || t.time || ''
  switch (t.type) {
    case 'once': return fmtDateTime(t.next_run_at)
    case 'weekly': return `每周 ${(t.weekdays || []).map(d => '日一二三四五六'[d % 7]).join('、')} ${clocks}`
    case 'monthly': return `每月 ${(t.month_days || []).join('、')} 日 ${clocks}`
    case 'recurring': return `每 ${Math.round((t.interval_seconds || 0) / 60)} 分钟`
    default: return `每日 ${clocks}`
  }
}

function CronActions({ user, task: t, edit }: { user: string; task: CronTaskSummary; edit: EditCron }) {
  const id = t.task_id
  const enable = (text: string) => void mutate(() => api.updateCron(user, id, { status: 'enabled' }), tr(text))
  return <>{t.user_defined && t.status !== 'running' && <button className="btn btn-ghost btn-sm" onClick={() => edit(id)}><Icon name="edit" small />{tr('编辑')}</button>}
    {t.user_defined && (['failed','timed_out','cancelled'].includes(t.status) || t.type === 'once' && t.status === 'completed') &&
      <button className="btn btn-outline btn-sm" onClick={() => t.type === 'once' ? edit(id, true) : enable('任务已重新启用')}>{tr(t.type === 'once' ? '重新排期' : '重新启用')}</button>}
    {['enabled','retry_wait'].includes(t.status) && <button className="btn btn-outline btn-sm" onClick={() => void mutate(() => api.updateCron(user, id, { status: 'paused' }), tr('定时任务已暂停'))}><Icon name="pause" small />{tr('暂停')}</button>}
    {t.status === 'paused' && <button className="btn btn-outline btn-sm" onClick={() => t.type === 'once' && (!t.next_run_at || Date.parse(t.next_run_at) <= Date.now()) ? edit(id, true) : enable('定时任务已恢复')}>{tr('恢复')}</button>}
    {t.user_defined && ['running', 'retry_wait'].includes(t.status) && <button className="btn btn-outline btn-sm" onClick={async () => {
      if (await Overlay.confirm({ title: tr('取消定时任务'), detail: t.title, confirmLabel: tr('取消定时任务'), tone: 'danger' })) await mutate(async () => {
        const result = await api.updateCron(user, id, { status: 'cancelled' })
        toast(tr(result.cancellation_requested ? '已请求取消，等待执行退出。' : '定时任务已取消。'), { kind: 'success' })
      }, '')
    }}>{tr('取消定时任务')}</button>}<div className="spacer" />
    {t.status !== 'running' && <button className="btn btn-danger btn-sm" onClick={async () => {
      if (await Overlay.confirm({ title: tr('删除定时任务'), description: tr('删除任务定义不会删除已有的执行记录，执行日志是只读保存的。'), detail: id, confirmLabel: tr('删除任务'), tone: 'danger' }))
        await mutate(() => api.deleteCron(user, id), tr('定时任务已删除'))
    }}><Icon name="trash" small />{tr('删除')}</button>}</>
}

function CronDetail({ user, task: t, edit, revision }: { user: string; task: CronTaskSummary; edit: EditCron; revision: number }) {
  const detail = useQuery({ queryKey: ['cron-detail', user, t.task_id, revision, t.status, t.latest_run_at, t.attempt_id, t.retry_attempts], enabled: t.user_defined, retry: false,
    queryFn: ({ signal }) => api.getCron(user, t.task_id, signal), refetchOnWindowFocus: false, gcTime: 0 })
  const cron = detail.data?.cron_task
  const reasons: Record<string,string> = { timeout: '执行超时', cancelled: '已取消', interrupted_pending_confirmation: '中断，待确认' }
  const rows: [string, ReactNode][] = [['调度', schedule(t)], ['任务类型', tr(CRON_TYPE_LABEL[t.type] || t.type)],
    ['下次执行', retryTime(t) || (t.next_run_at ? fmtDateTime(t.next_run_at) : '—')], ['上次执行', t.latest_run_at ? fmtDateTime(t.latest_run_at) : '—']]
  if (t.user_defined) rows.push(['单次执行时限', t.no_timeout ? tr('不限时') : t.timeout ? t.timeout + tr(' 秒') : tr('继承全局默认')],
    ['失败重试', <>{t.retry_attempts ?? 0} / {t.retry_max_retries ?? 0}{t.last_failure?.retry_exhausted && <span className="badge badge-danger">{tr('重试耗尽')}</span>}</>])
  if (t.last_failure) rows.push(['最近失败类别', <code>{[t.last_failure.category, t.last_failure.code].filter(Boolean).join(' / ')}</code>])
  rows.push(['上次状态', <Status value={t.last_state} />])
  if (t.last_stop_reason) rows.push(['上次停止原因', tr(reasons[t.last_stop_reason] ?? t.last_stop_reason)])
  rows.push(['来源', tr(t.user_defined ? '用户创建' : '系统维护（不可编辑）')], ['创建时间', fmtDateTime(t.created_at)])
  return <Panel item={t} subtitle={t.task_id} foot={<CronActions user={user} task={t} edit={edit} />}><Meta rows={rows} />
    <div><div className="doc-label">{tr('执行内容')}</div>{!t.user_defined ? <div className="banner banner-info"><Icon name="shield" />{tr('系统维护任务不通过网页回显内部 prompt，仅展示摘要信息。')}</div> :
      <div className="doc-content task-cron-preview">{detail.error ? <div role="alert">{detail.error.message}<button onClick={() => void detail.refetch()}>{tr('重试')}</button></div> :
        cron ? <Doc content={cron.prompt || tr('（无 prompt）')} readOnly /> : tr('正在读取任务详情；失败时可点击编辑重试。')}</div>}</div>
    {t.user_defined && !!cron?.occurrences?.length && <div><div className="doc-label">{tr('按计划触发分组的执行记录')}</div>
      {cron.occurrences.map(group => <details key={group.occurrence_id || group.attempts[0]?.id}><summary>{fmtDateTime(group.latest_at)} · {tr('{count} 次执行', { count: group.attempts.length })}</summary><Attempts items={group.attempts} /></details>)}</div>}</Panel>
}

function ExecutionDetail({ items }: { items: Execution[] }) {
  const ex = items[0]
  return <Panel item={ex} foot={<span className="faint">{tr('详情只读；可清理已完成的列表记录，原始日志和计划步骤结果保留。')}</span>}>
    <Meta rows={[[ '记录类型', tr(ex.kind === 'cron' ? '定时任务执行' : '计划步骤执行')], ['任务 ID', ex.task_id], ['状态', <Status value={ex.status} />], ['耗时', ex.duration_ms ? fmtDuration(ex.duration_ms) : '—'],
      ['执行时间', fmtDateTime(ex.updated_at)], ['记录来源', tr(ex.user_defined ? '用户创建' : '系统维护')]]} />
    {ex.occurrence_id && <div><div className="doc-label">{tr('按计划触发分组的执行记录')}</div><Attempts items={[...items].sort((a,b) => (a.run_attempt ?? 0) - (b.run_attempt ?? 0))} /></div>}
    {!!ex.error && !ex.occurrence_id && <div><div className="doc-label">{tr('错误信息')}</div><div className="tool-pre is-error">{typeof ex.error === 'string' ? ex.error : JSON.stringify(ex.error, null, 2)}</div></div>}
    {!!ex.result && <div><div className="doc-label">{tr('结果摘要')}</div><div className="doc-content"><Doc readOnly content={typeof ex.result === 'string' ? ex.result : '```json\n' + JSON.stringify(ex.result, null, 2) + '\n```'} /></div></div>}</Panel>
}

export function TaskViews({ user, tasks, tab, edit, enter, running, revision }: {
  user: string; tasks: TasksResponse; tab: string; edit: EditCron; enter: (p: PlanSummary) => void; running: boolean; revision: number
}) {
  const [views, setViews] = useState<Record<string, Filters>>({})
  const filters = views[tab] ?? { search: '', kind: 'all', id: '', page: 1 }
  const update = (changes: Partial<Filters>) => setViews(previous => ({ ...previous, [tab]: { ...filters, ...changes } }))
  const groups = useMemo(() => {
    const result = new Map<string, Execution[]>()
    for (const ex of [...tasks.executions].sort((a,b) => Date.parse(b.updated_at) - Date.parse(a.updated_at))) {
      const id = ex.kind === 'cron' && ex.occurrence_id ? `cron:${ex.task_id}:${ex.occurrence_id}` : ex.record_id!
      if (!result.has(id)) result.set(id, [])
      result.get(id)!.push(ex)
    }
    return result
  }, [tasks.executions])
  if (tab === 'exec') return <List key={tab} filters={filters} update={update} category="executions" placeholder={tr('搜索执行记录…')} rows={Array.from(groups, ([id, items]) => {
    const ex = items[0]
    return { id, taskId: ex.task_id, title: ex.title, kind: ex.kind, icon: ex.kind === 'cron' ? 'clock' : 'play', status: ex.status,
      meta: <><span>{tr(ex.kind === 'cron' ? '定时调度' : '计划步骤')}</span>{items.length > 1 && <span>{tr('{count} 次执行', { count: items.length })}</span>}
        {!!ex.duration_ms && <span>{fmtDuration(ex.duration_ms)}</span>}<span>{fmtRelative(ex.updated_at)}</span></>, detail: <ExecutionDetail items={items} /> }
  })} />
  if (tab === 'cron') return <List key={tab} filters={filters} update={update} category="crons" placeholder={tr('搜索定时任务…')} rows={[...tasks.cron_tasks].sort((a,b) => {
    const x = next(a), y = next(b)
    return x && y ? Date.parse(x) - Date.parse(y) : Number(!x) - Number(!y)
  }).map(t => ({ id: t.task_id, taskId: t.task_id, title: t.title, status: t.status, kind: 'cron', icon: 'clock',
    meta: <>{t.last_failure?.retry_exhausted && <span className="badge badge-danger">{tr('重试耗尽')}</span>}<span className="badge badge-outline">{tr(CRON_TYPE_LABEL[t.type] || t.type)}</span>
      {!t.user_defined && <span className="badge">{tr('系统维护')}</span>}<span>{retryTime(t) || (t.next_run_at ? tr('下次') + ' ' + fmtRelative(t.next_run_at).replace('后','') : tr('无下次执行'))}</span></>,
    detail: <CronDetail key={t.task_id} user={user} task={t} edit={edit} revision={revision} /> }))} />
  return <List key={tab} filters={filters} update={update} category="plans" placeholder={tr('搜索计划标题或 ID…')} rows={tasks.plans.map(p => ({ id: p.plan_id, taskId: p.plan_id, title: p.title, status: p.status, kind: 'plan', icon: 'tasks',
    meta: <><span className="mono">{p.plan_id}</span><span>{p.progress.completed}/{p.progress.total}</span><span>{fmtRelative(p.updated_at)}</span></>,
    detail: <PlanDetail user={user} plan={p} running={running} enter={enter} /> }))} />
}
