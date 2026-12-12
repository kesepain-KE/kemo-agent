import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { restartSystem } from '../api/client'
import { ApiError } from '../api/transport'
import { SystemRestartConfirmation } from '../components/SystemRestartConfirmation'
import type { ShellOutletContext } from '../components/appShellTypes'
import { t } from '../i18n'
import { scheduleRestartReturn } from '../pages/restartReturn'
import { KemoIcon } from '../reference/ReferenceIcon'
import { openWorkspaceAgentTask, openWorkspaceStoreTasks } from '../store/workspace'
import * as api from './api'
import { kindMeta, MarketDate, MarketEmpty, MarketProblem, marketPath, referenceStatusLabels, scopeLabels, sourceStateLabel } from './shared'
import styles from './market.module.css'

const statusLabels: Record<string, string> = {
  installed: '已安装', updating: '更新中', broken: '异常', uninstalling: '卸载中',
}
const originalRoutes = {
  knowledge: '/knowledge', agent: '/agents', tool: '/skills', skill: '/skills', sense: '/sense',
  expand: '/expand', message_route: '/messages', super_workflow: '',
}

export function Installed({ user, sessionId, chatRunning, search, onPreview }: Pick<ShellOutletContext, 'user' | 'sessionId' | 'chatRunning'> & {
  search: string; onPreview: (preview: api.Preview) => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [confirmRestart, setConfirmRestart] = useState(false)
  const [restarting, setRestarting] = useState(false)
  const [restartNote, setRestartNote] = useState('')
  const cleanup = useRef<(() => void) | undefined>(undefined)
  const mounted = useRef(false)
  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; cleanup.current?.() }
  }, [])
  const query = useQuery({
    queryKey: [...api.marketKey(user), 'installations'],
    queryFn: ({ signal }) => api.getBindings(user, signal), retry: false,
  })
  const rows = query.data?.installations.filter(row => row.ownership === 'store' && row.status !== 'uninstalled') ?? []
  const needsRestart = query.data?.restart_required ?? rows.some(row => row.status === 'installed' && row.restart_required)
  const tasks = useQuery({
    queryKey: api.tasksKey(user), queryFn: ({ signal }) => api.getTasks(user, signal),
    retry: false, refetchInterval: query => query.state.data?.queue_active ? 2000 : false,
  })
  const waiting = tasks.data?.queue_active
  const refreshInstallations = query.refetch
  useEffect(() => {
    if (waiting === false) void refreshInstallations()
  }, [waiting, refreshInstallations])
  const mayRestart = tasks.isSuccess && !tasks.data.queue_active && !chatRunning
  const preview = async (binding: api.Binding, action: 'update' | 'uninstall' | 'repair' | 'materialize') => {
    if (busy) return
    setBusy(true); setError(null)
    try { onPreview(await (action === 'materialize'
      ? api.previewMaterialization(user, binding.id) : api.previewBinding(user, binding.id, action))) }
    catch (cause) { setError(cause) }
    finally { setBusy(false) }
  }
  const restart = async () => {
    if (restarting || !mayRestart) return
    setConfirmRestart(false); setRestarting(true); setRestartNote('')
    const current = await tasks.refetch()
    if (!mounted.current) return
    if (!current.isSuccess || current.data.queue_active) {
      setRestartNote(t('队列忙碌或状态未知，暂不能重启。')); setRestarting(false); return
    }
    try {
      const port = Number(window.location.port || (window.location.protocol === 'https:' ? '443' : '80'))
      const result = await restartSystem(port)
      if (!mounted.current) return
      if (!result.ok) {
        setRestartNote(t('重启请求未被接受。')); setRestarting(false); return
      }
    } catch (cause) {
      if (!mounted.current) return
      if (cause instanceof ApiError) {
        setRestartNote(cause.message); setRestarting(false); return
      }
    }
    setRestartNote(t('正在等待服务恢复…'))
    cleanup.current = scheduleRestartReturn(user, sessionId, () => {
      setRestarting(false); setRestartNote(t('服务尚未恢复，请稍后重试。'))
    }, undefined, undefined, '/store/installed')
  }
  return <section className={styles.section} aria-label={t('已安装')}>
    <div className={styles.sectionHeading}><div><h2>{t('已安装')}</h2><p>{t('管理通过能力市场安装的项目。')}</p></div>
      <button type="button" disabled={query.isFetching} aria-busy={query.isFetching || undefined}
        onClick={() => void query.refetch()}><KemoIcon name="refresh" size={15} />{t('刷新')}</button>
    </div>
    {query.isPending && <p role="status">{t('加载中…')}</p>}
    {query.isError && <MarketProblem error={query.error} retry={() => void query.refetch()} />}
    {error != null && <MarketProblem error={error} />}
    {needsRestart && <div className={styles.problem} role="status"><KemoIcon name="power" size={18} /><span>
      <strong>{t('需要重启')}</strong>{' · '}{restartNote || (!mayRestart ? t('队列忙碌或状态未知，暂不能重启。') : t('完成任务后可手动重启。'))}
    </span><button type="button" disabled={restarting || !mayRestart} onClick={() => setConfirmRestart(true)}>{t('重启智能体')}</button></div>}
    {confirmRestart && <SystemRestartConfirmation onClose={() => setConfirmRestart(false)} onConfirm={() => void restart()} />}
    {query.isSuccess && !rows.length && <MarketEmpty icon="packageCheck" title={t('暂无安装记录')}>
      <Link to={marketPath('discover', search)}>{t('浏览能力')}</Link>
    </MarketEmpty>}
    {!!rows.length && <div className={styles.installedList}>{rows.map(row => {
      const original = [...new Set(row.kinds.map(kind => originalRoutes[kind]).filter(Boolean))]
      const mutable = row.can_manage !== false && ['installed', 'broken'].includes(row.status)
      const sourceLabel = sourceStateLabel(row.source_state)
      return <article key={row.id} className={styles.record}>
        <div><h3>{row.name || row.package_id}</h3><p>{row.source_name || row.source_id} · {row.version ? 'v' + row.version : '—'} · {t(scopeLabels[row.install_scope])} · <MarketDate value={row.installed_at} /></p>
          {row.binding_scope && <p>{t('绑定作用域')}：{t(scopeLabels[row.binding_scope])}{row.bound_user ? ` · ${row.bound_user}` : ''}{row.component_count != null ? ` · ${row.component_count} ${t('个组件')}` : ''}</p>}
          <div className={styles.tags}>
            <span>{t(statusLabels[row.status] ?? row.status)}</span>
            {sourceLabel && <span>{t(sourceLabel)}</span>}
            {row.enabled != null && <span>{t(row.enabled ? '已启用' : '已禁用')}</span>}
            {row.kinds.map(kind => <span key={kind}>{t(kindMeta[kind][0])}</span>)}
            {needsRestart && row.restart_required && <span>{t('需要重启')}</span>}
            {row.reference_status && row.reference_status !== 'ready' && <span title={row.unavailable_reason ?? undefined}>
              {t(referenceStatusLabels[row.reference_status] ?? row.reference_status)}</span>}
          </div>
        </div>
        <div className={styles.recordActions}>
          {row.can_manage !== false && row.last_task_id && <button type="button" onClick={() => {
            const task = tasks.data?.tasks.find(item => item.store_task_id === row.last_task_id || item.agent_task_id === row.last_task_id)
            if (task?.agent_task_id && task.source === 'store' && task.session_id) {
              openWorkspaceAgentTask(user, { id: task.agent_task_id, agent: task.agent_name, source: task.source, session_id: task.session_id })
            } else openWorkspaceStoreTasks(user)
          }}>{t('查看任务')}</button>}
          {original.map(path => <Link className={styles.button} key={path} to={path + search}>
            {t(kindMeta[row.kinds.find(kind => originalRoutes[kind] === path)!][0])}</Link>)}
          {mutable && row.status === 'broken' && <>
            <Link className={styles.button} to={marketPath('advanced', search) + '#store-diagnostics'}>{t('诊断')}</Link>
            <button type="button" disabled={busy} onClick={() => void preview(row, 'repair')}>{t('修复')}</button>
          </>}
          {mutable && row.available_version && <button type="button" disabled={busy} onClick={() => void preview(row, 'update')}>
            {t('更新')} · v{row.available_version}</button>}
          {row.reference_status === 'conflict' && <Link className={styles.button} to={marketPath('advanced', search) + '#store-diagnostics'}>{t('诊断')}</Link>}
          {row.needs_materialization && row.reference_status === 'needs_materialization' && <button type="button" disabled={busy}
            onClick={() => void preview(row, 'materialize')}>{t('初始化')}</button>}
          {mutable && <button type="button" disabled={busy} onClick={() => void preview(row, 'uninstall')}>{t('卸载')}</button>}
        </div>
      </article>
    })}</div>}
  </section>
}
