import { manualRefresh } from './shared.js'
import { t as tr, useLanguage } from '../i18n'
import { useCallback, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useLocation, useNavigate, useOutletContext } from 'react-router-dom'
import * as api from '../api/client'
import type { ShellOutletContext } from '../components/appShellTypes'
import { LoadingRows } from '../components/LoadingRows'
import { CronEditorDialog } from '../components/CronEditorDialog'
import { DocumentMarkdown } from '../components/DocumentMarkdown'
import { DocumentLinksContext, type DocumentLinks } from '../components/workspace/workspaceFileLink'
import { ModulePanel } from '../components/ModulePanel'
import { AgentsView, SkillsView } from './CatalogView'
import { MemoryView } from './MemoryView'
import { setContext } from './shared.js'
import { TaskViews } from './TaskViews'
import { TaskHeader } from './TaskHeader'
import { StatusView } from './StatusView'
import type { ModulePanelDefinition, ModulePanelResponse, ModulePanelValue, ExpandScope, TasksResponse } from '../types/api'
import { KnowledgeView } from './KnowledgeView'
import { disposeReferencePage, renderSection, toast } from './runtime.js'

type PageData = Record<string, any>

/** 按路由读取真实库存，不加载样例数据，也不为了首屏读取全部用户资源。 */
export async function loadReferenceData(route: string, user: string, sessionId: string, signal?: AbortSignal): Promise<PageData> {
  switch (route) {
    case '/agents': return { agents: await api.getAgents(user, signal) }
    case '/skills': return { skills: await api.getSkills(user) }
    case '/knowledge': return { knowledge: await api.getKnowledge(user) }
    case '/memory': return { memory: await api.getMemorySummary(user, signal) }
    case '/tasks': {
      const tasks = await api.getTasks(user, sessionId, signal)
      // 不把系统维护任务的执行记录混入用户任务记录。record_id 老数据可能为空。
      tasks.executions = tasks.executions.filter(item => item.kind !== 'cron' || item.user_defined !== false)
        .map((item, index) => ({ ...item, record_id: item.record_id || `${item.kind}:${item.task_id}:${item.updated_at}:${index}` }))
      return { tasks }
    }
    case '/sense': return { sense: await api.getSense(user) }
    case '/expand': return { expand: await api.getExpands(user) }
    default: throw new Error(`未注册的业务页面：${route}`)
  }
}


function EmbeddedPanel({ user, kind, name, scope, initial, panelError, refresh }: {
  user: string; kind: 'sense' | 'expand'; name: string; scope: ExpandScope;
  initial?: ModulePanelDefinition | null; panelError?: string; refresh: () => Promise<unknown>
}) {
  useLanguage()
  const client = useQueryClient()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const queryKey = ['reference-panel', user, kind, scope, name]
  const panelQuery = useQuery({
    queryKey,
    queryFn: () => kind === 'sense' ? api.getSenseModulePanel(user, name) : api.getExpandModulePanel(user, scope, name),
  })
  const update = async (action: () => Promise<unknown>) => {
    if (busy) return
    setBusy(true); setError('')
    try {
      await action()
      await (kind === 'sense' ? api.refreshSenseModule(user, name) : api.refreshExpandModule(user, scope, name))
      await client.invalidateQueries({ queryKey })
      await refresh()
      toast('模块配置和状态已更新', { kind: 'success' })
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '模块操作失败')
      throw cause
    } finally { setBusy(false) }
  }
  const initialData = initial ? { panel: initial, panel_error: panelError } as ModulePanelResponse : undefined
  return <ModulePanel kind={kind} data={panelQuery.data || initialData} loading={panelQuery.isLoading}
    busy={busy} error={error || (panelQuery.error instanceof Error ? panelQuery.error.message : '')}
    emptyText={panelError || (kind === 'sense' ? '此感知模块无可控组件' : '此模块没有声明配置面板')}
    onSave={(values, clearSecrets) => update(() => kind === 'sense'
      ? api.putSenseModulePanel(user, name, values, clearSecrets)
      : api.putExpandModulePanel(user, scope, name, values, clearSecrets))}
    onAction={(command: string, params: Record<string, ModulePanelValue>) => update(() => {
      if (command === 'refresh') return Promise.resolve()
      if (kind === 'sense') throw new Error('感知面板不提供动作接口，仅支持专用刷新')
      return api.invokeExpandModulePanelAction(user, scope, name, command, params)
    })} />
}

// 局部编辑器可在抽屉或正文中移动；离开文档后仅卸载该位置的 portal。
class ReferenceSlot extends HTMLElement {
  onChange?: (connected: boolean) => void
  connectedCallback() { this.onChange?.(true) }
  disconnectedCallback() { this.onChange?.(false) }
}
if (!customElements.get('kemo-reference-slot')) customElements.define('kemo-reference-slot', ReferenceSlot)

export function ReferencePage() {
  const language = useLanguage()
  const { user, sessionId, chatRunning, sessions } = useOutletContext<ShellOutletContext>()
  const location = useLocation()
  const navigate = useNavigate()
  const client = useQueryClient()
  const hostRef = useRef<HTMLDivElement>(null)
  const sectionRef = useRef<HTMLDivElement>(null)
  const [portals, setPortals] = useState<Map<HTMLElement, React.ReactPortal>>(new Map())
  const route = location.pathname
  const isStatus = route === '/status'
  const params = useMemo(() => Object.fromEntries(new URLSearchParams(location.search)), [location.search])
  const viewState = useMemo(() => ({ route, user, sessionId, params }), [route, user, sessionId, params])
  const legacy = ['/sense', '/expand'].includes(route)
  const [selected, setSelected] = useState<{ viewState: object; tab: string }>()
  const tab = selected?.viewState === viewState ? selected.tab : ['cron', 'exec'].includes(params.tab) ? params.tab : 'plans'
  const [cronEditor, setCronEditor] = useState<{ viewState: object; taskId?: string; reenable: boolean }>()
  const [cronDetailRevision, setCronDetailRevision] = useState(0)
  const closeCronEditor = useCallback(() => setCronEditor(undefined), [])
  const refreshCronDetail = useCallback(() => setCronDetailRevision(revision => revision + 1), [])
  const renderRef = useRef<{ active: boolean; busy: boolean } | null>(null)
  const forceRefreshRef = useRef(false)
  const queryKey = ['reference-page', route, user, route === '/tasks' ? sessionId : '']
  const pageQuery = useQuery({
    queryKey,
    queryFn: context => {
      const previous = client.getQueryData<PageData>(queryKey)
      if (legacy && previous && !forceRefreshRef.current && (renderRef.current?.busy || document.querySelector('.overlay:not([data-reference-independent])') ||
        hostRef.current?.contains(document.activeElement) && document.activeElement?.matches('input,textarea,select'))) return previous
      return loadReferenceData(route, user, sessionId, context.signal)
    },
    enabled: Boolean(user) && !isStatus,
    staleTime: 0,
    // 编辑、确认窗口和配置面板操作期间不销毁用户正在使用的 DOM。
    refetchOnWindowFocus: false,
    refetchInterval: query => {
      if (route === '/tasks') {
        const tasks: TasksResponse | undefined = query.state.data?.tasks
        if ((tasks?.summary.active_plans ?? 0) > 0) return 1_200
        if (tasks?.cron_tasks.some(task => task.status === 'running' || task.status === 'retry_wait')) return 3_000
        return 15_000
      }
      return false
    },
  })
  const snapshot = legacy ? pageQuery.data : Boolean(pageQuery.data)
  const { refetch } = pageQuery
  const runningRef = useRef(chatRunning)
  useLayoutEffect(() => { runningRef.current = chatRunning }, [chatRunning])
  useLayoutEffect(() => {
    const host = hostRef.current
    const section = sectionRef.current
    if (!snapshot || !host || !section || isStatus) return
    const cleanups: Array<() => void> = []
    const ctx: any = {
      user, sessionId, get running() { return runningRef.current }, params, viewState, active: true, busy: false, host,
      registerCleanup: (cleanup: () => void) => cleanups.push(cleanup),
      navigate: (path: string, extra: Record<string, string> = {}) => {
        const query = new URLSearchParams({ user, ...(sessionId ? { session: sessionId } : {}), ...extra })
        navigate(`${path}?${query}`)
      },
      refresh: async () => {
        forceRefreshRef.current = true
        try {
          const result = await refetch()
          if (result.error) throw result.error
        } finally { forceRefreshRef.current = false }
        await Promise.all(['overview', 'tasks', 'knowledge', 'skills', 'sense', 'expands', 'memory', 'agents', 'message-status']
          .map(key => client.invalidateQueries({ queryKey: [key, user] })))
      },
      restoreSwitches: legacy ? () => { void refetch() } : undefined,
    }
    const mount = (content: React.ReactNode) => {
      const node = document.createElement('kemo-reference-slot') as ReferenceSlot
      node.style.display = 'block'
      node.onChange = connected => {
        if (!ctx.active) return
        setPortals(previous => {
          const next = new Map(previous)
          if (connected) next.set(node, createPortal(content, node))
          else next.delete(node)
          return next
        })
      }
      return node
    }
    ctx.mountMarkdown = (content: string, options: { readOnly?: boolean; links?: DocumentLinks } = {}) => mount(
      <DocumentLinksContext.Provider value={options.links ?? null}>
        <DocumentMarkdown content={content} onWidgetAction={options.readOnly ? undefined : action => {
          if (action.type === 'copy') void import('../utils/clipboard').then(({ copyText }) => copyText(action.text))
          else ctx.navigate('/chat', { prompt: action.text }) // 业务文档动作只回填，不自动发起运行。
        }} />
      </DocumentLinksContext.Provider>)
    ctx.mountPanel = (panel: ModulePanelDefinition | null, options: any) => {
      return mount(<EmbeddedPanel user={user} kind={options.kind || 'expand'} name={options.name}
        scope={options.scope || 'global'} initial={panel} panelError={options.panelError} refresh={ctx.refresh} />)
    }
    setContext(ctx)
    if (legacy && typeof snapshot === 'object') {
      try {
        section.append(renderSection(route, ctx, snapshot))
      } catch (error) {
        const alert = document.createElement('div')
        alert.className = 'banner banner-danger'; alert.setAttribute('role', 'alert')
        alert.textContent = `页面渲染失败：${error instanceof Error ? error.message : String(error)}`
        section.append(alert)
        console.error(error)
      }
    }
    renderRef.current = ctx
    return () => {
      disposeReferencePage(ctx)
      cleanups.forEach(cleanup => cleanup())
      renderRef.current = null
      if (legacy) section.textContent = ''
      setPortals(previous => previous.size ? new Map() : previous)
    }
  }, [isStatus, tab, snapshot, legacy, route, user, sessionId, params, refetch, client, navigate, viewState, language])

  if (!user) return <div className="empty"><div className="empty-title">{tr("请先选择用户")}</div></div>
  if (isStatus) return <StatusView key={JSON.stringify([user, sessionId, location.search])} user={user} sessionId={sessionId} initialTab={params.tab} />
  if (pageQuery.isLoading) return <LoadingRows label={tr("正在读取真实数据…")} />
  if (pageQuery.isError && !pageQuery.data) return <div className="page"><div className="page-inner"><div className="banner banner-danger" role="alert">
    {pageQuery.error instanceof Error ? pageQuery.error.message : tr('读取失败')}
    <button className="btn btn-outline" onClick={() => void pageQuery.refetch()}>{tr("重试")}</button>
  </div></div></div>
  return <>{pageQuery.isError && <div className="banner banner-warning" role="alert">{tr("刷新失败，当前显示上次成功读取的数据。")}<button onClick={() => void pageQuery.refetch()}>{tr("重试")}</button></div>}
    <div key={JSON.stringify([route, user, sessionId, location.search])} className="reference-page-host" ref={hostRef}>
      <div className={route === '/knowledge' ? 'page knowledge-page' : 'page'}><div className="page-inner wide">
        {route === '/tasks' && pageQuery.data && <TaskHeader tasks={pageQuery.data.tasks} tab={tab}
          select={next => setSelected({ viewState, tab: next })} create={() => setCronEditor({ viewState, reenable: false })}
          refresh={() => void manualRefresh(() => pageQuery.refetch())} />}
        {pageQuery.data && route === '/agents' && <AgentsView user={user} data={pageQuery.data.agents} />}
        {pageQuery.data && route === '/skills' && <SkillsView user={user} data={pageQuery.data.skills} />}
        {pageQuery.data && route === '/knowledge' && <KnowledgeView user={user} data={pageQuery.data.knowledge} />}
        {pageQuery.data && route === '/memory' && <MemoryView user={user} initial={params.tier} data={pageQuery.data.memory} />}
        {pageQuery.data && route === '/tasks' && <TaskViews user={user} tasks={pageQuery.data.tasks} tab={tab} running={Boolean(chatRunning)}
          emptyAction={tab === 'plans' ? <button className="btn btn-outline" onClick={() => navigate('/chat?' + new URLSearchParams({ user, session: sessionId }))}>{tr('去对话描述目标')}</button>
            : tab === 'exec' ? <button className="btn btn-outline" onClick={() => setSelected({ viewState, tab: 'cron' })}>{tr('定时任务')}</button>
            : <button className="btn btn-outline" onClick={() => setCronEditor({ viewState, reenable: false })}>+ {tr('定时任务')}</button>}
          revision={cronDetailRevision} edit={(taskId, reenable = false) => setCronEditor({ viewState, taskId, reenable })}
          enter={plan => {
            if (chatRunning) return toast(tr('请先结束当前运行，再切换计划会话'), { kind: 'error' })
            if ((plan.source || 'web') !== 'web' || !plan.session_id) return toast(tr('此计划必须在其原来源渠道执行'), { kind: 'error' })
            if (!sessions?.some(item => item.session_id === plan.session_id)) return toast(tr('计划所属会话已清理或不可用，不能为孤立计划创建新会话'), { kind: 'error' })
            navigate('/chat?' + new URLSearchParams({ user, session: plan.session_id, plan_id: plan.plan_id }))
          }} />}
        <div ref={sectionRef} style={{ display: 'contents' }} />
      </div></div>
    </div>
    {Array.from(portals.values())}
    {route === '/tasks' && cronEditor && cronEditor.viewState === viewState && <CronEditorDialog
      key={JSON.stringify([user, sessionId, cronEditor.taskId, cronEditor.reenable])}
      user={user} taskId={cronEditor.taskId} reenable={cronEditor.reenable}
      onClose={closeCronEditor} onSaved={refreshCronDetail} />}
  </>
}
