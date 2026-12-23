import { SpringSelect } from '../SpringSelect'
import { manualRefresh } from '../../reference/shared.js'
import { useQuery } from '@tanstack/react-query'
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { t, useLanguage } from '../../i18n'
import * as api from '../../module-workspace/api'
import { needsPagePermission, PagePermission, permissionLabels } from '../../module-workspace/PagePermission'
import { WorkspaceContent } from '../../module-workspace/WorkspaceContent'
import type { Scope } from '../../module-workspace/types'
import { KemoIcon } from '../KemoIcon'
import { useWorkspaceStore } from '../../store/workspace'
import { GlobalConfirmDialog } from '../GlobalConfirmDialog'
import styles from './Workspace.module.css'

const scopes = { global: '全局', shared: '共享', user: '用户' } as const
type Selection = { kind: 'expand' | 'sense'; scope: Scope | 'all'; module: string; page: string }
const initial: Selection = { kind: 'expand', scope: 'all', module: '', page: '' }

export function ModuleConsole({ user, active, onDirtyChange }: {
  user: string; active: boolean; onDirtyChange: (dirty: boolean) => void
}) {
  useLanguage()
  const [selection, setSelection] = useState(initial)
  const [selectorsOpen, setSelectorsOpen] = useState(true)
  const selectorsId = useId()
  const [pending, setPending] = useState<Selection>()
  const [permission, setPermission] = useState<'grant' | 'revoke' | null>(null)
  const [dirty, setDirty] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const content = useRef<HTMLDivElement>(null)
  const { kind, scope, module, page: selectedPage } = selection
  const query = useQuery({
    queryKey: ['workspace-module-console', user, kind],
    queryFn: ({ signal }) => api.inventory(user, kind, signal),
    enabled: active && !!user,
    refetchInterval: active ? 5000 : false, retry: false, refetchOnWindowFocus: false,
  })
  const rows = query.data?.items.filter(row => scope === 'all' || row.scope === scope) || []
  const item = rows.find(row => row.key === module)
  const page = item?.pages.find(row => row.id === selectedPage) || item?.pages.find(row => row.id === item.default_page) || item?.pages[0]
  const { refetch } = query
  const refresh = useCallback(() => refetch(), [refetch])
  const changeDirty = useCallback((value: boolean) => { setDirty(value); onDirtyChange(value) }, [onDirtyChange])
  useEffect(() => {
    if (!active) content.current?.querySelectorAll<HTMLMediaElement>('video,audio').forEach(media => {
      if (!media.paused) media.pause()
    })
  }, [active])
  const applySelection = (value: Selection) => {
    setError(''); changeDirty(false); setSelection(value)
  }
  const select = (value: Selection) => {
    if (dirty) setPending(value)
    else applySelection(value)
  }
  const setAccess = async () => {
    if (!item || !permission || busy) return
    setBusy(true); setError('')
    try {
      await api.permissions(user, item, permission === 'grant' ? item.requested_permissions : [])
      await refresh()
      setPermission(null)
    } catch (cause) { setError(cause instanceof Error ? cause.message : t('模块操作失败')) }
    finally { setBusy(false) }
  }
  const needsAccess = item && page && needsPagePermission(item, page)
  const selectionSummary = !selectorsOpen && item && page
    ? `${t(kind === 'expand' ? '拓展' : '感知')} · ${item.title} · ${t(page.label)}` : ''
  return <>
    <div className={styles.toolbar}><KemoIcon name="panelsTopLeft" /><strong>{t('模块操控台')}</strong>
      {dirty && <span className={styles.status}>{t('未保存')}</span>}
      <button type="button" className={styles.icon} aria-label={t('刷新')} title={t('刷新')} disabled={query.isFetching}
        onClick={() => void manualRefresh(refresh)}><KemoIcon name="refresh" size={15} /></button></div>
    <div id={selectorsId} className={`${styles.toolbar} ${styles.consoleSelectors}`} hidden={!selectorsOpen} inert={!selectorsOpen}>
      <label>{t('类型')}<SpringSelect disabled={busy} value={kind} onChange={event => select({
        ...initial, kind: event.target.value as Selection['kind'], scope: event.target.value === 'sense' ? 'global' : 'all',
      })}><option value="expand">{t('拓展')}</option><option value="sense">{t('感知')}</option></SpringSelect></label>
      <label>{t('模块作用域')}<SpringSelect disabled={busy || kind === 'sense'} value={scope}
        onChange={event => select({ ...selection, scope: event.target.value as Selection['scope'], module: '', page: '' })}>
        {kind === 'expand' && <option value="all">{t('全部')}</option>}
        {Object.entries(scopes).filter(([value]) => kind === 'expand' || value === 'global').map(([value, label]) =>
          <option key={value} value={value}>{t(label)}</option>)}
      </SpringSelect></label>
      <label>{t('模块')}<SpringSelect value={item?.key || ''} disabled={busy || !rows.length}
        onChange={event => select({ ...selection, module: event.target.value, page: '' })}>
        <option value="">{t('请选择')}</option>
        {rows.map(row => <option key={row.key} value={row.key}>{row.title} · {t(scopes[row.scope])}</option>)}
      </SpringSelect></label>
      <label>{t('模块功能')}<SpringSelect value={page?.id || ''} disabled={busy || !item?.pages.length}
        onChange={event => select({ ...selection, page: event.target.value })}>
        {!page && <option value="">{t('请选择')}</option>}
        {item?.pages.map(row => <option key={row.id} value={row.id}>{t(row.label)}</option>)}
      </SpringSelect></label>
    </div>
    {(page || !selectorsOpen) && <div className={`${styles.toolbar} ${styles.consoleSelectorBar}`}>
      {selectionSummary && <span className={`${styles.status} ${styles.consoleSelection}`} title={selectionSummary}>{selectionSummary}</span>}
      {page?.type === 'web' && !needsAccess && !!item?.granted_permissions.length && <button type="button" className={styles.button} disabled={busy}
        onClick={() => { setError(''); setPermission('revoke') }}><KemoIcon name="shield" size={15} />{t('撤销页面权限')}</button>}
      <button type="button" className={`${styles.button} ${styles.consoleToggle}`} aria-expanded={selectorsOpen} aria-controls={selectorsId}
        onClick={() => setSelectorsOpen(open => !open)}>
        <KemoIcon name="chevronDown" size={15} />{t(selectorsOpen ? '折叠类型选择' : '展开类型选择')}
      </button>
    </div>}
    {query.isError && <div className={styles.notice} role="alert">{query.error.message}</div>}
    {active && query.isPending && <p className={styles.hint} role="status">{t('正在读取模块…')}</p>}
    <div className={styles.consoleContent} ref={content}>
      {item && page ? needsAccess ? <PagePermission page={page} disabled={busy}
        onGrant={() => { setError(''); setPermission('grant') }} />
        : <WorkspaceContent key={`${item.key}:${page.id}`} user={user} item={item} page={page}
          active={active} refresh={refresh} onDirtyChange={changeDirty}
          onExpand={() => useWorkspaceStore.getState().patch(user, { maximized: true })} />
        : query.isSuccess && <div className={styles.empty}><KemoIcon name="panelsTopLeft" size={26} />{t(rows.length ? '选择一个模块开始管理' : '没有匹配的模块')}</div>}
    </div>
    <GlobalConfirmDialog open={!!pending} title={t('放弃未保存的修改？')}
      description={t('离开当前页面会丢失未保存的输入。')} icon={<KemoIcon name="arrowLeft" size={19} />}
      confirmLabel={t('放弃并继续')} onCancel={() => setPending(undefined)}
      onConfirm={() => { if (pending) applySelection(pending); setPending(undefined) }} />
    <GlobalConfirmDialog open={!!permission} title={t(permission === 'grant' ? '授予插件页面权限？' : '撤销插件页面权限？')}
      description={t(permission === 'grant'
        ? '页面将能够使用列出的本模块能力。后端插件代码仍按现有本机执行模型运行。' : '当前页面实例将失效，后续操作会被拒绝。')}
      detail={permission === 'grant' ? item?.requested_permissions.map(value => t(permissionLabels[value] || value)).join('\n') : item?.title}
      icon={<KemoIcon name="shield" size={19} />} confirmLabel={t(permission === 'grant' ? '确认授权' : '确认撤销')}
      pending={busy} error={error} onCancel={() => setPermission(null)} onConfirm={() => void setAccess()} />
  </>
}
