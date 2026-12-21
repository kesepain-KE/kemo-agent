import { panelMotion } from '../hooks/panelMotion'
import { createContext, useContext, useLayoutEffect, useId, useRef, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { t } from '../i18n'
import { KemoIcon } from '../components/KemoIcon'
import { marketError, type Kind, type Scope } from './api'
import styles from './market.module.css'

export const kindMeta = {
  knowledge: ['知识库', 'knowledge'],
  agent: ['子智能体', 'bot'],
  tool: ['工具', 'wrench'],
  skill: ['技能', 'workflow'],
  sense: ['感知', 'sense'],
  expand: ['拓展', 'blocks'],
  message_route: ['消息路由', 'route'],
  super_workflow: ['超级工作流', 'workflow'],
} as const
export const scopeLabels: Record<Scope, string> = { user: '用户', shared: '共享', global: '全局' }
export const actionLabels = { install: '安装', update: '更新', uninstall: '卸载', repair: '修复', materialize: '初始化' } as const
export const referenceStatusLabels: Record<string, string> = {
  ready: '已就绪', needs_materialization: '待初始化', restart_required: '待重启',
  conflict: '资源冲突', broken: '安装异常', stale: '当前版本不可用',
}
const supportedScopes: Record<Exclude<Kind, 'super_workflow'>, Scope[]> = {
  knowledge: ['user', 'shared'], agent: ['user'], tool: ['shared'], skill: ['user', 'shared'],
  sense: ['global'], expand: ['user', 'shared'], message_route: ['user'],
}
export const availableScopes = (kind: Kind, scopes: Scope[]) =>
  kind === 'super_workflow' ? scopes : scopes.filter(scope => supportedScopes[kind].includes(scope))
export const marketPath = (page: string, search: string) => `/store/${page}${search}`

export function MarketProblem({ error, retry }: { error: unknown; retry?: () => void }) {
  return <div className={styles.problem} role="alert"><KemoIcon name="alertCircle" size={18} />
    <span>{marketError(error)}</span>{retry && <button type="button" onClick={retry}>{t('重试')}</button>}
  </div>
}

export function MarketEmpty({ title, children, icon = 'blocks' }: { title: string; children?: ReactNode; icon?: string }) {
  return <div className={styles.empty}><span><KemoIcon name={icon} size={23} className="ki-on-show" /></span><strong>{title}</strong>{children}</div>
}

export function FavoriteEmpty({ search }: { search: string }) {
  return <MarketEmpty icon="heart" title={t('暂无收藏')}>
    <Link to={marketPath('discover', search)}>{t('浏览能力')}</Link>
  </MarketEmpty>
}

export function MarketPanel({ icon, title, description, action, children, id }: {
  icon: string; title: string; description?: string; action?: ReactNode; children: ReactNode; id?: string
}) {
  const titleId = useId()
  return <article className={`setting-section ${styles.panel}`} id={id} aria-labelledby={titleId}>
    <header className={`setting-section-head ${styles.panelHeading}`}>
      <div className="setting-copy">
        <h3 id={titleId}><KemoIcon name={icon} size={18} />{title}</h3>
        {description && <span>{description}</span>}
      </div>
      {action}
    </header>
    <div className={styles.panelBody}>{children}</div>
  </article>
}

export function MarketPanelRow({ children, control }: { children: ReactNode; control: ReactNode }) {
  return <div className={styles.panelRow}>
    <div className="setting-copy">{children}</div>
    {control}
  </div>
}

const DialogClose = createContext<(() => void) | undefined>(undefined)

export function MarketDismiss({ disabled, children }: { disabled: boolean; children: ReactNode }) {
  const dismiss = useContext(DialogClose)
  return <button type="button" disabled={disabled} onClick={dismiss}>{children}</button>
}

export function MarketDialog({ title, onClose, busy = false, children, anchor }: {
  title: string; onClose: () => void; busy?: boolean; children: ReactNode; anchor?: HTMLElement | null
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const motion = useRef<Animation | undefined>(undefined)
  const id = useId()
  useLayoutEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    motion.current = panelMotion(dialog, anchor?.getBoundingClientRect(), true)
    return () => {
      motion.current?.cancel()
      dialog.close()
    }
  }, [anchor])
  const dismiss = () => {
    const dialog = ref.current
    if (!dialog || busy || dialog.inert) return
    const entering = motion.current
    if (entering?.playState === 'running') entering.reverse()
    else motion.current = panelMotion(dialog, anchor?.getBoundingClientRect(), false, true)
    const exit = motion.current
    if (!exit) return onClose()
    dialog.inert = true
    const finish = () => { if (ref.current === dialog) onClose() }
    void exit.finished.then(finish, finish)
  }
  return <dialog ref={ref} className={styles.dialog} aria-labelledby={id} onCancel={event => {
    event.preventDefault()
    dismiss()
  }}>
    <header><h2 id={id}>{title}</h2><button type="button" className={styles.iconButton} aria-label={t('关闭')}
      disabled={busy} onClick={dismiss}><KemoIcon name="close" size={17} /></button></header>
    <DialogClose.Provider value={dismiss}>{children}</DialogClose.Provider>
  </dialog>
}

export function DownloadAction({ url, children }: { url: string; children: ReactNode }) {
  return <a className={styles.button} href={url} download><KemoIcon name="download" />{children}</a>
}

export function MarketDate({ value }: { value?: string }) {
  const date = value ? new Date(value) : null
  return date && Number.isFinite(date.getTime()) ? <time dateTime={value}>{date.toLocaleDateString(document.documentElement.lang || 'zh-CN')}</time> : <>—</>
}

export function sourceStateLabel(state?: 'listed' | 'unlisted' | 'unavailable') {
  if (state === 'unlisted') return '当前索引不再列出'
  if (state === 'unavailable') return '来源不可用'
  return null
}
