import { SpringSelect } from './SpringSelect'
import { SelectionPill } from './SelectionPill'
import { SideDrawer } from './SideDrawer'
import { t as tr, useLanguage } from '../i18n'
import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import {
  BookOpenCheck,
  Boxes,
  Layers3,
  LoaderCircle,
  Package,
  PlugZap,
  Quote,
  Search,
  Share2,
  UserRound,
  X,
} from 'lucide-react'
import type { PackageReference, ReferenceCandidate } from '../market/api'
import { referenceStatusLabels } from '../market/shared'
import styles from './CapabilityReferenceDrawer.module.css'

export type CapabilityKind = 'expand' | 'skill' | 'plugin'
export type CapabilityScope = 'global' | 'shared' | 'user'
type ReferenceTab = 'package' | CapabilityKind

export interface CapabilityReferenceItem {
  id: string
  kind: CapabilityKind
  scope: CapabilityScope
  name: string
  title: string
  description: string
  path: string
  instructionsPath?: string
  status: string
}

type ScopeFilter = 'all' | CapabilityScope

const kindLabels: Record<ReferenceTab, string> = {
  package: '能力包',
  expand: '拓展',
  skill: '技能',
  plugin: '插件',
}

const kindIcons = {
  package: Package,
  expand: Boxes,
  skill: BookOpenCheck,
  plugin: PlugZap,
}

const scopeLabels: Record<CapabilityScope, string> = {
  global: '全局',
  shared: '共享',
  user: '用户',
}

const scopeIcons = {
  global: Layers3,
  shared: Share2,
  user: UserRound,
}

const scopeOrder: readonly CapabilityScope[] = ['global', 'shared', 'user']

const emptyHelp: Record<ReferenceTab, string> = {
  package: '可前往能力市场安装能力包。',
  expand: '可前往拓展页面接入拓展模块。',
  skill: '可前往技能页面安装共享技能或用户技能。',
  plugin: '可前往技能与插件页面检查全局插件。',
}

export interface CapabilityReferenceDrawerProps {
  open: boolean
  items: CapabilityReferenceItem[]
  packages?: PackageReference[]
  loading?: Partial<Record<ReferenceTab, boolean>>
  error?: Partial<Record<ReferenceTab, boolean>>
  onClose: () => void
  onReference: (item: CapabilityReferenceItem) => void
  onPackageReference?: (item: PackageReference, candidate: ReferenceCandidate) => void
  onMaterialize?: (bindingId: string) => void
}

export function CapabilityReferenceDrawer({
  open,
  items,
  packages = [],
  loading = {},
  error = {},
  onClose,
  onReference,
  onPackageReference,
  onMaterialize,
}: CapabilityReferenceDrawerProps) {
  useLanguage()
  const [kind, setKind] = useState<ReferenceTab>('package')
  const [selected, setSelected] = useState<Record<string, string>>({})
  const [scope, setScope] = useState<ScopeFilter>('all')
  const [query, setQuery] = useState('')
  const searchRef = useRef<HTMLInputElement>(null)
  const normalizedQuery = query.trim().toLocaleLowerCase()
  const kindItems = useMemo(() => items.filter((item) => item.kind === kind), [items, kind])
  const scopeOptions = useMemo<ScopeFilter[]>(() => {
    const available = new Set(kindItems.map((item) => item.scope))
    const scopes = scopeOrder.filter((value) => available.has(value))
    return scopes.length > 1 ? ['all', ...scopes] : scopes
  }, [kindItems])
  const filteredItems = useMemo(() => kindItems.filter((item) => (
    (scope === 'all' || item.scope === scope)
    && (!normalizedQuery || `${item.title} ${item.name} ${item.description} ${item.path} ${item.status}`
      .toLocaleLowerCase()
      .includes(normalizedQuery))
  )), [kindItems, normalizedQuery, scope])

  useEffect(() => {
    if (open) requestAnimationFrame(() => searchRef.current?.focus())
    else {
      setKind('package')
      setSelected({})
      setScope('all')
      setQuery('')
    }
  }, [open])

  useEffect(() => {
    if (!scopeOptions.includes(scope)) setScope(scopeOptions[0] ?? 'all')
  }, [scope, scopeOptions])

  const selectKind = (value: ReferenceTab) => {
    setKind(value)
    setScope('all')
  }
  const KindIcon = kindIcons[kind]
  const busy = Boolean(loading[kind])
  const failed = Boolean(error[kind])
  const packageItems = kind === 'package' ? packages.filter(item =>
    `${item.name} ${item.package_id} ${item.source_id}`.toLocaleLowerCase().includes(normalizedQuery)) : []

  return createPortal(<>
    <SideDrawer open={open} className={styles.drawer} label={tr('能力引用')} backdropLabel={tr('关闭能力引用')}
      onBackdrop={onClose} onEscape={onClose}>
      <div className="drawer-head">
        <div className={styles.headerLead}>
          <span className={styles.headerIcon}><KindIcon size={18} /></span>
          <span className="context-drawer-heading"><strong>{tr('引用能力')}</strong><span>{tr('{count} 项能力', { count: items.length + packages.length })}</span></span>
        </div>
        <button type="button" className="icon-btn" onClick={onClose} aria-label={tr('关闭能力引用')}><X size={17} /></button>
      </div>

      <div className={`drawer-body ${styles.body}`}>
        <nav className={styles.kindTabs + ' pill-host pill-options'} aria-label={tr('能力类型')} role="tablist">
          <SelectionPill value={kind} elastic />
          {(Object.keys(kindLabels) as ReferenceTab[]).map((value) => {
            const Icon = kindIcons[value]
            return <button
              key={value}
              type="button"
              role="tab"
              aria-selected={kind === value}
              onClick={() => selectKind(value)}
            ><Icon size={15} /><span>{tr(kindLabels[value])}</span></button>
          })}
        </nav>

        <label className={styles.searchBox}>
          <Search size={17} />
          <input
            ref={searchRef}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder={tr('搜索{kind}名称、说明或路径…', { kind: tr(kindLabels[kind]) })}
            aria-label={tr('搜索{kind}', { kind: tr(kindLabels[kind]) })}
          />
          {query && <button type="button" onClick={() => setQuery('')} aria-label={tr('清空{kind}搜索', { kind: tr(kindLabels[kind]) })}><X size={15} /></button>}
        </label>

        {scopeOptions.length > 0 && <nav className={styles.scopeTabs + ' pill-host pill-options'} aria-label={tr('{kind}层级', { kind: tr(kindLabels[kind]) })}>
          <SelectionPill value={scope} elastic />
          {scopeOptions.map((value) => <button
            key={value}
            type="button"
            aria-pressed={scope === value}
            onClick={() => setScope(value)}
          >{value === 'all' ? tr('全部') : scopeLabels[value]}</button>)}
        </nav>}

        <div className={styles.results}>
          {busy && <div className={styles.empty}><LoaderCircle className={styles.spinning} size={22} /><strong>{tr('正在加载{kind}', { kind: tr(kindLabels[kind]) })}</strong></div>}
          {failed && !busy && <div className={styles.empty}><KindIcon size={22} /><strong>{tr('{kind}加载失败', { kind: tr(kindLabels[kind]) })}</strong><span>{tr("关闭后重新打开即可再次加载。")}</span></div>}
          {!busy && !failed && packageItems.map(item => {
            const key = `${item.source_id}:${item.package_id}`
            const bindingId = selected[key] ?? item.default_binding_id ?? item.candidates[0].binding_id
            const candidate = item.candidates.find(value => value.binding_id === bindingId)
            const awaiting = candidate?.status === 'needs_materialization'
            const status = candidate?.status ?? 'stale'
            return <article className={styles.packageCard} key={key}>
              <Package size={18} />
              <div className={styles.packageCopy}>
                <strong>{item.name}</strong>
                {candidate && <small>v{candidate.version} · {tr(scopeLabels[candidate.binding_scope])} · {candidate.component_count} {tr('个组件')}</small>}
                <small title={item.source_id}>{item.source_id} · {tr(referenceStatusLabels[status] ?? status)}</small>
                {candidate?.unavailable_reason && <small>{candidate.unavailable_reason}</small>}
                {(item.candidates.length > 1 || !candidate) && <SpringSelect aria-label={tr('{name} 的安装绑定', { name: item.name })} value={candidate ? bindingId : ''}
                  onChange={event => setSelected(current => ({ ...current, [key]: event.target.value }))}>
                  {!candidate && <option value="">{tr('请选择')}</option>}
                  {item.candidates.map(value => <option key={value.binding_id} value={value.binding_id}>
                    {tr(scopeLabels[value.binding_scope])} · v{value.version} · {tr(referenceStatusLabels[value.status] ?? value.status)}
                  </option>)}
                </SpringSelect>}
              </div>
              {awaiting && onMaterialize
                ? <button type="button" className={styles.initialize} onClick={() => onMaterialize(bindingId)}>{tr('初始化后引用')}</button>
                : <button type="button" className={styles.referenceButton} aria-label={tr('引用 {title}', { title: item.name })}
                  disabled={!candidate?.referenceable} onClick={() => candidate && onPackageReference?.(item, candidate)}>
                  <Quote size={14} /><span>{tr('引用')}</span>
                </button>}
            </article>
          })}
          {!busy && !failed && filteredItems.map((item) => {
            const ScopeIcon = scopeIcons[item.scope]
            return <article className={styles.capabilityCard} key={item.id}>
              <span className={`${styles.cardIcon} ${styles[item.scope]}`}><ScopeIcon size={18} /></span>
              <span className={styles.cardCopy}>
                <strong>{item.title || item.name}</strong>
                <span>{item.description || item.path}</span>
                <small>{item.name} · {item.status}</small>
              </span>
              <span className={`${styles.scopeBadge} ${styles[item.scope]}`}>{scopeLabels[item.scope]}</span>
              <button type="button" className={styles.referenceButton} onClick={() => onReference(item)} aria-label={tr('引用 {title}', { title: item.title || item.name })}>
                <Quote size={14} /><span>{tr("引用")}</span>
              </button>
            </article>
          })}
          {!busy && !failed && filteredItems.length === 0 && packageItems.length === 0 && <div className={styles.empty}>
            <KindIcon size={22} />
            <strong>{(kind === 'package' ? packages : kindItems).length ? tr('没有匹配的{kind}', { kind: tr(kindLabels[kind]) }) : tr('暂无{kind}', { kind: tr(kindLabels[kind]) })}</strong>
            <span>{(kind === 'package' ? packages : kindItems).length ? tr('请调整搜索词。') : emptyHelp[kind]}</span>
          </div>}
        </div>
      </div>
    </SideDrawer>
  </>, document.body)
}
