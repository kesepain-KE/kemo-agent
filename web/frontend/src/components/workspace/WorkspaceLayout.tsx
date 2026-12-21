import { type CSSProperties, type KeyboardEvent, type ReactNode, lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { t, useLanguage } from '../../i18n'
import { useIconReplay } from '../../hooks/useIconReplay'
import { KemoIcon } from '../KemoIcon'
import { openWorkspaceAgents, openWorkspaceBlank, openWorkspaceJobs, openWorkspaceModuleConsole, openWorkspaceStoreTasks, openWorkspaceSummary, useWorkspaceStore, type WorkspaceTab } from '../../store/workspace'
import { GlobalConfirmDialog } from '../GlobalConfirmDialog'
import { ShellJobs, ShellJobView } from './ShellJobs'
import { ScratchNote } from './ScratchNote'
import { WorkspaceUser } from './workspaceFileLink'
import styles from './Workspace.module.css'

const FilePreview = lazy(() => import('../../reference/FilePreview').then(module => ({ default: module.FilePreview })))
const AgentTasks = lazy(() => import('./AgentTasks').then(module => ({ default: module.AgentTasks })))
const AgentTaskView = lazy(() => import('./AgentTasks').then(module => ({ default: module.AgentTaskView })))
const StoreTasks = lazy(() => import('./StoreTasks').then(module => ({ default: module.StoreTasks })))
const ModuleConsole = lazy(() => import('./ModuleConsole').then(module => ({ default: module.ModuleConsole })))
const SessionSummaryCard = lazy(() => import('./SessionSummaryCard').then(module => ({ default: module.SessionSummaryCard })))

const tabIcons = {
  blank: 'notebookPen', agents: 'bot', 'agent-task': 'bot', file: 'file', jobs: 'tasks', job: 'terminal',
  'store-tasks': 'packageCheck', 'module-console': 'panelsTopLeft', summary: 'layers',
} as const

function tabTitle(tab: WorkspaceTab) {
  return ['file', 'job', 'agent-task'].includes(tab.type) ? tab.title : t(tab.title)
}

function tabSource(tab: WorkspaceTab) {
  if (tab.type === 'file') return tab.source?.workspacePath || [tab.area, tab.file.relative_path].filter(Boolean).join(' / ')
  if (tab.type === 'job' || tab.type === 'agent-task') return [tab.source, tab.sessionId].filter(Boolean).join(' · ')
}

export function WorkspaceLauncher({ user }: { user: string }) {
  useLanguage()
  const current = useWorkspaceStore(state => state.users[user])
  return <button className="icon-btn" aria-label={t('工作面板')} title={t('工作面板')} aria-expanded={current?.open || false} disabled={!user}
    onClick={() => current?.tabs.length ? useWorkspaceStore.getState().patch(user, { open: !current.open }) : openWorkspaceBlank(user)}><KemoIcon name="panelRight" /></button>
}

function FilePane({ user, tab, active }: { user: string; tab: Extract<WorkspaceTab, { type: 'file' }>; active: boolean }) {
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!active) ref.current?.querySelectorAll('video,audio').forEach(element => (element as HTMLMediaElement).pause())
  }, [active])
  return <div ref={ref} className={styles.pane}>
    <FilePreview user={user} area={tab.area} source={tab.source} file={tab.file} active={active} onClose={() => useWorkspaceStore.getState().close(user, tab.id)} />
  </div>
}

export function WorkspaceLayout({ user, sessionId, isMember = false, children }: {
  user: string; sessionId: string; isMember?: boolean; children: ReactNode
}) {
  useLanguage()
  const workspace = useWorkspaceStore(state => state.users[user])
  const root = useRef<HTMLDivElement>(null)
  const panel = useRef<HTMLElement>(null)
  const [size, setSize] = useState(0)
  const [dragging, setDragging] = useState(false)
  const [consoleDirtyUser, setConsoleDirtyUser] = useState('')
  const [confirmCloseUser, setConfirmCloseUser] = useState('')
  const onConsoleDirty = useCallback((value: boolean) => setConsoleDirtyUser(value ? user : ''), [user])
  const zoom = useIconReplay()
  const zoomLabel = t(workspace?.maximized ? '还原面板' : '最大化面板')
  const open = Boolean(user && workspace?.open && workspace.tabs.length)
  const overlayLayout = size < 1000 || workspace?.maximized
  const overlay = Boolean(open && overlayLayout)
  const maxWidth = Math.max(360, Math.min(800, size - 540))
  const width = Math.max(360, Math.min(workspace?.width || 480, maxWidth))
  const activeTab = workspace?.tabs.find(tab => tab.id === workspace.activeId)
  const origin = activeTab && tabSource(activeTab)
  const tabs = [...(workspace?.tabs || [])].sort((a, b) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned)))

  useEffect(() => { setConsoleDirtyUser(''); setConfirmCloseUser('') }, [user])
  useLayoutEffect(() => {
    const element = root.current
    if (!element) return
    const update = () => setSize(element.getBoundingClientRect().width)
    update()
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', update)
      return () => window.removeEventListener('resize', update)
    }
    const observer = new ResizeObserver(update)
    observer.observe(element)
    return () => observer.disconnect()
  }, [])
  useEffect(() => {
    if (!overlay) return
    const previous = document.activeElement as HTMLElement | null
    panel.current?.querySelector<HTMLElement>('button')?.focus({ preventScroll: true })
    return () => { if (previous?.isConnected) previous.focus({ preventScroll: true }) }
  }, [overlay, user])
  useLayoutEffect(() => {
    if (!open) return
    panel.current?.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')
      ?.parentElement?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' })
  }, [open, size, workspace?.activeId, workspace?.tabs])
  const resize = (value: number) => useWorkspaceStore.getState().patch(user, { width: Math.max(360, Math.min(value, maxWidth)) })
  const closeTab = (tab: WorkspaceTab) => {
    if (tab.type === 'module-console' && consoleDirtyUser === user) setConfirmCloseUser(user)
    else useWorkspaceStore.getState().close(user, tab.id)
  }
  const tabKey = (event: KeyboardEvent, index: number) => {
    let next = index
    if (event.key === 'ArrowRight') next = (index + 1) % tabs.length
    else if (event.key === 'ArrowLeft') next = (index + tabs.length - 1) % tabs.length
    else if (event.key === 'Home') next = 0
    else if (event.key === 'End') next = tabs.length - 1
    else return
    event.preventDefault()
    useWorkspaceStore.getState().select(user, tabs[next].id)
    panel.current?.querySelectorAll<HTMLElement>('[role="tab"]')[next]?.focus()
  }
  return <WorkspaceUser.Provider value={user}><div ref={root} className={styles.layout} data-workspace-open={open} data-workspace-overlay={overlay}
    data-workspace-dragging={dragging} style={{ '--workspace-width': `${width}px` } as CSSProperties}>
    <div className={styles.main} inert={overlay}>{children}</div>
    {open && !overlay && <div className={styles.resize} role="separator" aria-label={t('调整工作面板宽度')} aria-orientation="vertical"
      aria-valuemin={360} aria-valuemax={maxWidth} aria-valuenow={Math.round(width)} tabIndex={0} style={{ right: width - 4 }}
      onPointerDown={event => { event.currentTarget.setPointerCapture(event.pointerId); setDragging(true) }}
      onPointerMove={event => { if (dragging && root.current) resize(root.current.getBoundingClientRect().right - event.clientX) }}
      onPointerUp={event => { event.currentTarget.releasePointerCapture(event.pointerId); setDragging(false) }}
      onLostPointerCapture={() => setDragging(false)}
      onKeyDown={event => {
        if (event.nativeEvent.isComposing) return
        if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) {
          event.preventDefault()
          resize(event.key === 'Home' ? 360 : event.key === 'End' ? maxWidth : width + (event.key === 'ArrowLeft' ? 24 : -24))
        }
      }} />}
    <aside ref={panel} className={`${styles.panel} ${overlayLayout ? styles.overlay : ''}`} style={{ width }} inert={!open} aria-hidden={!open} data-workspace-panel
      role={overlay ? 'dialog' : 'complementary'} aria-label={t('工作面板')} aria-modal={overlay || undefined}
      onKeyDown={event => {
        if (event.key === 'Escape') {
          event.stopPropagation()
          // 原生选择器优先收起，下一次 Esc 才关闭工作面板。
          if (event.defaultPrevented || event.nativeEvent.isComposing || event.target instanceof HTMLOptionElement ||
            (event.target instanceof HTMLSelectElement && window.CSS?.supports?.('selector(:open)') && event.target.matches(':open'))) return
          useWorkspaceStore.getState().patch(user, { open: false })
          return
        }
        if (event.key !== 'Tab' || !overlay) return
        const controls = [...(panel.current?.querySelectorAll<HTMLElement>('button:not(:disabled),input,textarea,select,[tabindex="0"],a[href]') || [])].filter(element => element.getClientRects().length)
        const first = controls[0], last = controls.at(-1)
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus() }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus() }
      }}>
      <div className={styles.head}>
        <strong>{t('工作面板')}</strong>
        <div className={styles.headActions}>
          <button type="button" className={styles.icon} data-current={activeTab?.type === 'blank'} aria-label={t('草稿本')} title={t('草稿本')} onClick={() => openWorkspaceBlank(user)}><KemoIcon name="notebookPen" /></button>
          <button type="button" className={styles.icon} data-current={activeTab?.type === 'agents'} aria-label={t('智能体任务')} title={t('智能体任务')} onClick={() => openWorkspaceAgents(user)}><KemoIcon name="bot" /></button>
          <button type="button" className={styles.icon} data-current={activeTab?.type === 'jobs'} aria-label={t('Shell 后台任务')} title={t('Shell 后台任务')} onClick={() => openWorkspaceJobs(user)}><KemoIcon name="tasks" /></button>
          {!isMember && <button type="button" className={styles.icon} data-current={activeTab?.type === 'store-tasks'} aria-label={t('能力安装任务')} title={t('能力安装任务')} onClick={() => openWorkspaceStoreTasks(user)}><KemoIcon name="packageCheck" /></button>}
          {!isMember && <button type="button" className={styles.icon} data-current={activeTab?.type === 'module-console'} aria-label={t('模块操控台')} title={t('模块操控台')} onClick={() => openWorkspaceModuleConsole(user)}><KemoIcon name="panelsTopLeft" /></button>}
          <button type="button" className={styles.icon} data-current={activeTab?.type === 'summary'} aria-label={t('摘要卡片')} title={t('摘要卡片')} onClick={() => openWorkspaceSummary(user)}><KemoIcon name="layers" /></button>
          <div className={styles.headControls}>
            <button type="button" className={styles.icon} aria-label={zoomLabel} title={zoomLabel} data-icon-playing={zoom.playing || undefined}
              onClick={() => {
                useWorkspaceStore.getState().patch(user, { maximized: !workspace?.maximized })
                zoom.replay()
              }}><KemoIcon key={zoom.iconKey} name={workspace?.maximized ? 'minimize2' : 'maximize2'} /></button>
            <button type="button" className={styles.icon} aria-label={t('收起工作面板')} title={t('收起工作面板')}
              onClick={() => useWorkspaceStore.getState().patch(user, { open: false })}><KemoIcon name="panelRightClose" /></button>
          </div>
        </div>
      </div>
      <div className={styles.tabs} role="tablist" aria-label={t('工作面板标签')}>
        {tabs.map((tab, index) => <div className={styles.tab} key={tab.id} data-active={tab.id === workspace?.activeId}>
          <button className={styles.tabButton} role="tab" id={`workspace-tab-${index}`} aria-controls={`workspace-pane-${index}`} aria-selected={tab.id === workspace?.activeId}
            tabIndex={tab.id === workspace?.activeId ? 0 : -1} title={[tabTitle(tab), tabSource(tab)].filter(Boolean).join(' · ')} onClick={() => useWorkspaceStore.getState().select(user, tab.id)} onKeyDown={event => tabKey(event, index)}>
            <KemoIcon name={tabIcons[tab.type]} size={14} /><span>{tabTitle(tab)}</span>
          </button>
          <button className={styles.icon} aria-label={`${tab.pinned ? t('取消固定标签') : t('固定标签')} ${tabTitle(tab)}`} aria-pressed={Boolean(tab.pinned)}
            onClick={() => useWorkspaceStore.getState().pin(user, tab.id)}><KemoIcon name="pin" size={12} filled={tab.pinned} /></button>
          <button className={styles.icon} aria-label={`${t('关闭标签')} ${tabTitle(tab)}`} onClick={() => closeTab(tab)}><KemoIcon name="close" size={14} /></button>
        </div>)}
      </div>
      {workspace?.notice && <div className={styles.notice} role="status"><span>{t(workspace.notice)}</span><button className={styles.icon} aria-label={t('关闭')} onClick={() => useWorkspaceStore.getState().patch(user, { notice: '' })}><KemoIcon name="close" size={14} /></button></div>}
      {origin && <div className={styles.origin} title={origin} dir="auto">{origin}</div>}
      <div className={styles.body}>
        {tabs.map((tab, index) => {
          const active = Boolean(open && tab.id === workspace?.activeId)
          return <section className={styles.pane} id={`workspace-pane-${index}`} role="tabpanel" aria-labelledby={`workspace-tab-${index}`} hidden={tab.id !== workspace?.activeId} key={`${user}:${tab.id}`}>
            <Suspense fallback={<p className={styles.hint} role="status">{t('加载中…')}</p>}>
              {tab.type === 'blank' ? <ScratchNote user={user} sessionId={sessionId} />
                : tab.type === 'file' ? <FilePane user={user} tab={tab} active={active} />
                : tab.type === 'jobs' ? <ShellJobs user={user} sessionId={sessionId} active={active} />
                : tab.type === 'agents' ? <AgentTasks user={user} sessionId={sessionId} active={active} />
                : tab.type === 'agent-task' ? <AgentTaskView user={user} taskId={tab.taskId} sessionId={tab.sessionId} source={tab.source} active={active} />
                : tab.type === 'job' ? <ShellJobView user={user} jobId={tab.jobId} sessionId={tab.sessionId} source={tab.source} active={active} />
                : tab.type === 'store-tasks' ? <StoreTasks key={user} user={user} active={active} />
                : tab.type === 'summary' ? active && <SessionSummaryCard key={sessionId} user={user} sessionId={sessionId} />
                : <ModuleConsole user={user} active={active} onDirtyChange={onConsoleDirty} />}
            </Suspense>
          </section>
        })}
      </div>
    </aside>
    <GlobalConfirmDialog open={!!user && confirmCloseUser === user} title={t('放弃未保存的修改？')}
      description={t('离开当前页面会丢失未保存的输入。')} icon={<KemoIcon name="arrowLeft" size={19} />}
      confirmLabel={t('放弃并继续')} onCancel={() => setConfirmCloseUser('')}
      onConfirm={() => { setConfirmCloseUser(''); setConsoleDirtyUser(''); useWorkspaceStore.getState().close(user, 'module-console') }} />
  </div></WorkspaceUser.Provider>
}
