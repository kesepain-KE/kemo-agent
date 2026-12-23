import { manualRefresh } from './shared.js'
import { useVisibleSelection } from '../hooks/useVisibleSelection'
import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { t as tr, useLanguage } from '../i18n'
import * as api from '../api/client'
import type { RuntimeStatusResponse } from '../types/api'
import { RuntimeCongestion } from '../components/RuntimeCongestion'
import { RuntimePending } from './RuntimePending'
import { RuntimePrompt } from './RuntimePrompt'
import { UsageArc } from '../components/UsageArc'
import { SelectionPill } from '../components/SelectionPill'
import { UsageExplorer } from './UsageExplorer'
import { fmtNum } from './shared.js'
import { ReferenceIcon } from '../components/KemoIcon'
import { RUNTIME_TABS, renderStatusPanel } from './status.js'

function useRuntimeSection(user: string, sessionId: string, sections: string[], active = true) {
  return useQuery({
    queryKey: ['runtime-status', user, sessionId, sections.join(',')],
    queryFn: ({ signal }) => api.getRuntimeStatus(user, sessionId, sections, signal),
    enabled: Boolean(user) && active,
    refetchInterval: 30_000,
    refetchOnWindowFocus: false,
  })
}

function included(data: RuntimeStatusResponse | undefined, section: string) {
  return data?.included_sections?.includes(section) ? data : undefined
}

function useRuntimeView(user: string, sessionId: string, tab: string) {
  const apiRead = useRuntimeSection(user, sessionId, ['api'])
  const maintenance = useRuntimeSection(user, sessionId, ['maintenance'])
  const prompt = useRuntimeSection(user, sessionId, ['summary', 'prompt'], tab === 'prompt')
  const external = useRuntimeSection(user, sessionId, ['external'], tab === 'external')
  const storage = useRuntimeSection(user, sessionId, ['storage'], tab === 'storage')
  const provider = included(apiRead.data, 'api')?.api
  const readCapabilities = Boolean(user && tab === 'api' && provider?.type === 'kemo' && provider.configured)
  const capabilities = useQuery({
    queryKey: ['runtime-status', user, sessionId, 'capabilities', provider?.model, provider?.base_url],
    queryFn: ({ signal }) => api.getKemoModelCapabilities(user, provider!.model, false, signal),
    enabled: readCapabilities,
    refetchInterval: 30_000,
    refetchOnWindowFocus: false,
  })
  const reads = new Map([['api', apiRead], ['maintenance', maintenance], ['prompt', prompt],
    ['external', external], ['storage', storage]])
  const detail = reads.get(tab)
  return {
    tab, provider, apiError: apiRead.error?.message, apiPending: apiRead.isPending,
    updatedAt: detail?.dataUpdatedAt,
    context: included(prompt.data, 'summary')?.context,
    routes: included(external.data, 'external')?.message_routes.summary,
    maintenance: included(maintenance.data, 'maintenance')?.system_cron,
    maintenancePending: maintenance.isPending,
    maintenanceError: maintenance.error?.message,
    runtime: included(detail?.data, tab),
    detailPending: detail?.isPending,
    detailError: detail?.error?.message,
    capability: readCapabilities ? capabilities.data?.capabilities : undefined,
    capabilityPending: readCapabilities && capabilities.isPending,
    capabilityError: readCapabilities ? capabilities.error?.message : undefined,
  }
}

export function StatusView({ user, sessionId, initialTab }: { user: string; sessionId: string; initialTab?: string }) {
  const language = useLanguage()
  const [params] = useSearchParams()
  const [tab, select] = useState(RUNTIME_TABS.find(item => item.key === initialTab)?.key ?? 'maintenance')
  const view = useRuntimeView(user, sessionId, tab)
  const { context, provider, routes, runtime, maintenanceError, detailError } = view
  const count = view.maintenance?.pending_confirmation_count
  const client = useQueryClient()
  const navigate = useNavigate()
  const panel = useRef<HTMLDivElement>(null)
  const tabs = useVisibleSelection<HTMLDivElement>(tab + ':' + language)
  const sequence = useRef(0)
  const { capability, capabilityPending, capabilityError } = view
  const apiLimit = tab === 'api' ? context?.max_tokens : undefined
  const [refreshed, setRefreshed] = useState(0)
  useLayoutEffect(() => {
    sequence.current++
    setRefreshed(0)
  }, [user, sessionId, tab])
  const viewState = useRef({})
  const logs = useRef<(() => Promise<boolean>) | undefined>(undefined)
  useLayoutEffect(() => {
    const host = panel.current
    if (!host || tab === 'prompt' || tab === 'tokens' || (!runtime && tab !== 'logs')) return
    const ctx = {
      user, active: true, viewState: viewState.current, refreshLogs: undefined,
      navigate: (path: string, extra: Record<string, string> = {}) => {
        const query = new URLSearchParams({ user, ...(sessionId ? { session: sessionId } : {}), ...extra })
        navigate(path + '?' + query)
      },
    }
    const detail = renderStatusPanel(ctx, { tab, runtime, capability, capabilityPending, capabilityError, context: { max_tokens: apiLimit } })
    host.append(detail.element)
    logs.current = ctx.refreshLogs
    return () => {
      ctx.active = false
      logs.current = undefined
      detail.dispose()
      detail.element.remove()
    }
  }, [tab, runtime, user, sessionId, language, navigate, capability, capabilityPending, capabilityError, apiLimit])
  const refresh = async () => {
    const id = ++sequence.current
    setRefreshed(0)
    const [read, log] = await Promise.allSettled([
      client.refetchQueries({ queryKey: ['runtime-status', user, sessionId], type: 'active' }, { throwOnError: true }),
      logs.current?.(),
    ])
    if (sequence.current === id && read.status === 'fulfilled' && log.status === 'fulfilled' && log.value !== false) {
      setRefreshed(id)
      return true
    }
    return false
  }
  const failedMaintenance = view.maintenance?.tasks?.filter(task => task.last_state === 'failed' || task.status === 'failed').length
  const issues = [
    view.apiError && { key: 'api', text: tr('读取失败') + ' · ' + tr('API 配置') },
    maintenanceError && { key: 'maintenance', text: tr('系统维护任务状态读取失败') },
    detailError && !['api', 'maintenance'].includes(tab) && { key: tab, text: tr('读取失败') + ' · ' + tr(RUNTIME_TABS.find(item => item.key === tab)!.label) },
    view.capabilityError && { key: 'api', text: tr('模型能力读取失败') },
    !view.apiError && provider && !provider.configured && { key: 'api', text: tr('API 配置') + ' · ' + tr('待配置') },
    !!routes?.error_transports && { key: 'external', text: tr('消息路由') + ' · ' + tr('部分异常') },
    !!failedMaintenance && { key: 'maintenance', text: tr('调度与维护') + ' · ' + tr('失败') + ' ' + failedMaintenance },
    !!count && { key: 'maintenance', text: tr('系统维护任务待确认') + ' ' + count },
  ].filter((item): item is { key: string; text: string } => !!item)
  // 分区尚未返回不是诊断异常，不能在导航上方临时插入一行。
  const incomplete = (!view.apiPending && !provider) || (!view.maintenancePending && count == null)
    || (!view.detailPending && tab !== 'logs' && tab !== 'tokens' && !runtime)
  const checking = view.apiPending || view.maintenancePending || view.detailPending || view.capabilityPending
  const showProblems = issues.length > 0 || incomplete
  useEffect(() => {
    if (!refreshed) return
    if (showProblems || checking) { setRefreshed(0); return }
    const timer = window.setTimeout(() => setRefreshed(0), 3500)
    return () => window.clearTimeout(timer)
  }, [refreshed, showProblems, checking])
  const cards = [
    { key: 'api', label: 'API 配置', icon: 'cpu', value: provider?.model,
      foot: view.apiError ? tr('读取失败') : provider && provider.type + ' · ' + tr(provider.configured ? '已配置' : '待配置') },
    { key: 'tokens', label: '上下文占用', icon: 'gauge', value: context?.available ? Number(context.percent).toFixed(1) + '%' : undefined,
      foot: context && (context.available ? fmtNum(context.used_tokens) + ' / ' + fmtNum(context.max_tokens) + ' tokens' : tr('暂不可用')) },
    { key: 'prompt', label: '上下文卡片', icon: 'chat', value: context && context.cards_active + ' / ' + context.last_seq,
      foot: context && (context.available && context.compression_threshold != null ? tr('压缩阈值') + ' ' + fmtNum(context.compression_threshold) + ' tokens' : tr('压缩阈值暂不可用')) },
    { key: 'external', label: '消息路由', icon: 'route', value: routes && routes.connected_transports + ' / ' + routes.total_transports,
      foot: routes && tr(routes.error_transports ? '部分异常' : '无错误通道') },
  ]
  return <div className="reference-page-host"><div className="page diagnostics"><div className="page-inner wide">
    <div className="page-head"><div className="page-head-copy"><h1 className="page-title">{tr('运行诊断')}</h1></div>
      <button className="btn btn-outline" onClick={() => void manualRefresh(refresh)}><ReferenceIcon name="refresh" small />{tr('刷新')}</button></div>
    {(showProblems || (!checking && refreshed > 0)) && <div className="diagnosis-summary" key={showProblems ? 'issues' : refreshed}
      data-tone={issues.length ? 'warning' : showProblems ? 'neutral' : 'success'}>
      <strong role="status">{tr(issues.length ? '部分异常' : incomplete ? '检查未完成' : '已检查的项目未见异常')}</strong>
      {issues.map(item => <button className="btn btn-outline btn-sm" key={item.key + item.text}
        onClick={() => select(item.key)}>{item.text}</button>)}
      {!!view.updatedAt && <time dateTime={new Date(view.updatedAt).toISOString()}>{new Date(view.updatedAt).toLocaleTimeString(language)}</time>}
    </div>}
    {count != null && count > 0 && <div role="status" className="banner banner-warning" aria-label={tr('系统维护任务待确认')}>
      {tr('有 {count} 个系统维护任务因中断暂停，等待确认后恢复。', { count })} {tr('请先核对已执行操作，再显式恢复任务。')}</div>}
    {maintenanceError ? <div role="alert" className="banner banner-warning">{tr('系统维护任务状态读取失败')}: {maintenanceError}</div>
      : view.maintenancePending ? <span className="sr-only" role="status">{tr('正在读取系统维护任务状态…')}</span>
      : count == null && <div className="runtime-muted" role="status">{tr('系统维护任务状态未提供')}</div>}
    <div className="stat-row" aria-busy={view.apiPending || view.maintenancePending}>{cards.map(item => <button key={item.key} className="stat ki-trigger" title={item.value || tr(item.label)}
      aria-pressed={tab === item.key} onClick={() => select(item.key)}>
      <div className="stat-label"><ReferenceIcon name={item.icon} small />{tr(item.label)}</div>
      <div className="stat-value" style={item.key === 'api' ? { fontSize: 'var(--t-md)', marginTop: 8 } : undefined}>
        {item.key === 'tokens' && context?.available && Number.isFinite(context.percent) && <>
          <UsageArc percent={context.percent} />
          <progress className="sr-only" aria-label={tr('上下文占用')} value={Math.min(100, Math.max(0, context.percent))} max={100} />
        </>}
        {item.value || '—'}
      </div>
      <div className="stat-foot">{item.foot || tr('未读取')}</div></button>)}</div>
    <div ref={tabs} className="tabs pill-host"><SelectionPill value={tab} elastic />{RUNTIME_TABS.map(item => <button key={item.key} aria-pressed={tab === item.key}
      className={'tab ki-trigger' + (tab === item.key ? ' is-active' : '')} onClick={() => select(item.key)}>
      <ReferenceIcon name={item.icon} small />{tr(item.label)}</button>)}</div>
    {tab === 'maintenance' && <RuntimeCongestion user={user} sessionId={sessionId} />}
    {detailError
      ? <div role="alert" className="banner banner-warning">{runtime ? tr('刷新失败，当前显示上次成功读取的数据。') : detailError}</div>
      : view.detailPending ? <RuntimePending key={tab} />
      : !runtime && tab !== 'logs' && tab !== 'tokens' && <div className="runtime-muted" role="status">{tr('服务端未返回此分区')}</div>}
    {tab === 'prompt' ? runtime && <RuntimePrompt key={user + ':' + sessionId} prompt={runtime.prompt} />
      : tab === 'tokens' ? <UsageExplorer key={JSON.stringify([user, sessionId, params.get('usage')])}
        user={user} sessionId={sessionId} current={params.get('usage') === 'session'} />
      : <div ref={panel} />}
  </div></div></div>
}
