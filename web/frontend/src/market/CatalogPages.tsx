import { SpringSelect } from '../components/SpringSelect'
import { countRefresh } from '../reference/shared.js'
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { DocumentMarkdown } from '../components/DocumentMarkdown'
import { t, useLanguage } from '../i18n'
import { KemoIcon } from '../components/KemoIcon'
import * as api from './api'
import type { CatalogEntry, CatalogFilters, Kind, Preview, Scope } from './api'
import { availableScopes, FavoriteEmpty, kindMeta, MarketDate, MarketDialog, MarketDismiss, MarketEmpty, MarketProblem, marketPath, scopeLabels, sourceStateLabel } from './shared'
import { useMarketRefresh } from './useMarketRefresh'
import styles from './market.module.css'

const sourceLabels = { official: '官方', third_party: '第三方', local: '本地' } as const
const sortOptions = { relevance: '综合排序', updated: '最近更新', downloads: '下载次数', name: '名称' } as const
const initialFilter: CatalogFilters = { q: '', kinds: [], tags: [], sort: 'relevance', source: '', compatible: false, page: 1 }

function CardImage({ src, className, children }: { src?: string; className: string; children?: ReactNode }) {
  const [failed, setFailed] = useState(false)
  const url = api.httpUrl(src)
  if (!url || failed) return children ? <div className={className}>{children}</div> : null
  return <div className={className}>
    <img src={url} alt="" loading="lazy" decoding="async" referrerPolicy="no-referrer" onError={() => setFailed(true)} />
  </div>
}

function CatalogCards({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    if (typeof ResizeObserver === 'undefined') return
    const grid = ref.current!
    const cards = grid.querySelectorAll<HTMLElement>(':scope > article')
    const place = () => {
      const style = getComputedStyle(grid)
      const columns = Number(style.getPropertyValue('--card-columns'))
      if (columns < 2) {
        delete grid.dataset.staggered
        return
      }
      const gap = parseFloat(style.columnGap)
      const bottoms = Array<number>(columns).fill(0)
      const heights = Array.from(cards, card => card.getBoundingClientRect().height)
      // 按目录顺序放入当前最短列，保留 DOM 和键盘顺序。
      cards.forEach((card, i) => {
        const column = bottoms.indexOf(Math.min(...bottoms))
        card.style.setProperty('--card-column', String(column))
        card.style.setProperty('--card-top', `${bottoms[column]}px`)
        bottoms[column] += heights[i] + gap
      })
      grid.style.setProperty('--cards-height', `${Math.max(...bottoms) - gap}px`)
      grid.dataset.staggered = ''
    }
    place()
    let frame = 0
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(frame)
      frame = requestAnimationFrame(place)
    })
    observer.observe(grid)
    cards.forEach(card => observer.observe(card, { box: 'border-box' }))
    return () => {
      observer.disconnect()
      cancelAnimationFrame(frame)
    }
  }, [children])
  return <div ref={ref} className={styles.cards} data-cascade>{children}</div>
}

function PackageLinks({ item }: { item: CatalogEntry }) {
  const links = [
    [item.source_url, '源码'], [item.readme_url, '文档'], [item.issues_url, '问题追踪'], [item.privacy_url, '隐私政策'],
  ] as const
  return <div className={styles.links}>{links.map(([value, label]) => {
    const url = api.httpUrl(value)
    return url ? <a key={label} href={url} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">
      {t(label)}<KemoIcon name="externalLink" size={12} />
    </a> : null
  })}</div>
}

function PackageTags({ item }: { item: CatalogEntry }) {
  return <div className={styles.tags}>
    {[...new Set([item.primary_kind, ...item.kinds])].map(kind => <span key={kind}>{t(kindMeta[kind][0])}</span>)}
    {item.tags.map(tag => <span key={`tag:${tag}`}>{tag === api.otherTag ? t(tag) : tag}</span>)}
    {item.license && <span>{item.license}</span>}
  </div>
}

function packageAction(item: CatalogEntry) {
  if (item.compatible === false) return '不兼容'
  if (item.status === 'unavailable') return '来源不可用'
  if (item.method) return '查看方法'
  if (!availableScopes(item.primary_kind, item.supported_scopes).length) return '不支持的作用域'
  if (item.status === 'installed') return '已安装'
  return item.status === 'update_available' ? '更新' : '安装'
}

function PackageCard({ item, favorite, favoriteDisabled, onFavorite, onOpen, search }: {
  item: CatalogEntry; favorite: boolean; favoriteDisabled: boolean; onFavorite: () => void; onOpen: (configure: boolean, card: HTMLElement | null) => void; search: string
}) {
  const card = useRef<HTMLElement>(null)
  const [, icon] = kindMeta[item.primary_kind]
  const number = useLanguage()
  const action = packageAction(item)
  return <article ref={card} className={styles.card}>
    <div className={styles.cardTop}>
      <CardImage key={item.developer?.avatar_url} src={item.developer?.avatar_url} className={styles.avatar}><KemoIcon name={icon} /></CardImage>
      <span>{item.developer?.name || item.source_name || item.source_id}</span>
      <span className={styles.sourceTag} title={item.source_name || item.source_id}>
        {t(sourceLabels[item.source_trust || 'third_party'])}
      </span>
      <button type="button" className={styles.iconButton} aria-label={t(favorite ? '取消收藏' : '收藏')} aria-pressed={favorite}
        disabled={favoriteDisabled} onClick={onFavorite}><KemoIcon name="heart" size={17} filled={favorite} /></button>
    </div>
    <div className={styles.cardContent}>
      <h3><button type="button" title={item.name} onClick={() => onOpen(false, card.current)}><span>{item.name}</span></button></h3>
      {item.summary && <p title={item.summary}>{item.summary}</p>}
      <CardImage key={item.images[0]} src={item.images[0]} className={styles.cover} />
      <PackageTags item={item} />
      <div className={styles.cardMeta}>
        <span>v{item.version}</span><MarketDate value={item.published_at} /><span title={t('下载次数')}>
          <KemoIcon name="download" size={13} />{item.downloads?.toLocaleString(number) ?? '—'}
        </span>
      </div>
      <PackageLinks item={item} />
    </div>
    <div className={styles.cardFooter}>
      <small title={`${t('兼容范围')} · ${item.compatibility}`}>{item.compatibility}</small>
      {action === '已安装' || action === '更新' ? <div className={styles.inlineActions}>
        <Link className={styles.button} to={marketPath('installed', search)}>{t(action)}</Link>
        <button type="button" onClick={() => onOpen(true, card.current)}>{t('新增绑定')}</button>
      </div>
        : <button type="button" disabled={action !== '安装' && action !== '查看方法'} onClick={() => onOpen(true, card.current)}>{t(action)}</button>}
    </div>
  </article>
}

function PackageDialog({ user, item, configure, card, onClose, onMissing, onPreview }: {
  user: string; item: CatalogEntry; configure: boolean; card: HTMLElement | null; onClose: () => void; onMissing: () => void
  onPreview: (preview: Preview) => void
}) {
  const [version, setVersion] = useState(item.version)
  const [wantedScope, setScope] = useState<Scope | ''>('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const detail = useQuery({
    queryKey: [...api.marketKey(user), 'package', item.source_id, item.id],
    queryFn: ({ signal }) => api.getPackage(user, item.source_id, item.id, signal), retry: false,
  })
  useEffect(() => {
    if (!busy && api.packageNoLongerListed(detail.error)) onMissing()
  }, [busy, detail.error, onMissing])
  const listings = detail.data ? [detail.data.package, ...detail.data.versions] : [item]
  const current = listings.find(value => value.version === version) ?? listings[0]
  const versions = [...new Set(listings.map(value => value.version))]
  const action = packageAction(current)
  const bindingScopes = (current.primary_kind === 'message_route' ? ['user'] as const : ['user', 'shared', 'global'] as const)
    .filter(value => !detail.data?.bound_scopes?.includes(value))
  const [wantedBinding, setBinding] = useState<Scope>('user')
  const bindingScope = bindingScopes.includes(wantedBinding) ? wantedBinding : bindingScopes[0]
  const canPreview = detail.isSuccess && !detail.isFetching && (action === '安装' || Boolean(detail.data.bound_scopes)
    && ['已安装', '更新'].includes(action))
  const scopes = availableScopes(current.primary_kind, current.supported_scopes)
  const scope = wantedScope && scopes.includes(wantedScope) ? wantedScope : scopes[0]
  const method = useQuery({
    queryKey: [...api.marketKey(user), 'method', current.source_id, current.id, current.version],
    queryFn: ({ signal }) => api.getMethod(user, current, signal),
    enabled: detail.isSuccess && packageAction(current) === '查看方法', retry: false,
  })
  const versionPicker = <label className={styles.field}>{t('版本')}<SpringSelect value={current.version} disabled={busy}
    onChange={event => { setVersion(event.target.value); setScope(''); setError(null) }}>
    {versions.map(value => <option key={value} value={value}>v{value}</option>)}
  </SpringSelect></label>
  const preview = async () => {
    if (!scope || !bindingScope || busy || !canPreview) return
    setBusy(true); setError(null)
    try {
      const result = await api.previewPackage(user, current, scope, bindingScope)
      onPreview(result)
      onClose()
    } catch (cause) { setError(cause) }
    finally { setBusy(false) }
  }
  if (current.method) return <MarketDialog anchor={card} title={current.name} onClose={onClose}>
    <div className={styles.dialogBody}>
      <PackageTags item={current} />
      <p className={styles.caution}>{t('仅预览第三方方法，不安装或执行。')}</p>
      {versionPicker}
      {detail.isError && <MarketProblem error={detail.error} retry={() => void detail.refetch()} />}
      {packageAction(current) !== '查看方法' ? <p className={styles.muted}>{t(packageAction(current))}</p>
        : method.isError ? <MarketProblem error={method.error} retry={() => void method.refetch()} />
          : !method.data ? <p className={styles.muted} role="status">{t('加载中…')}</p>
            : <>
              <pre className={styles.methodDocument}>{method.data.text}</pre>
              <dl className={styles.facts}><div><dt>SHA-256</dt><dd><code>{method.data.sha256}</code></dd></div></dl>
            </>}
    </div>
  </MarketDialog>
  return <MarketDialog anchor={card} title={current.name} onClose={onClose} busy={busy}>
    <div className={styles.dialogBody}>
      <PackageTags item={current} />
      {detail.data?.description ? <DocumentMarkdown content={detail.data.description} /> : <p className={styles.prose}>{current.summary}</p>}
      {current.source_trust !== 'official' && current.source_trust !== 'local' &&
        <p className={styles.caution}>{t('第三方来源，安装前请审查。')}</p>}
      {detail.isError && <MarketProblem error={detail.error} retry={() => void detail.refetch()} />}
      <dl className={styles.facts}>
        <div><dt>{t('来源')}</dt><dd>{current.source_name || current.source_id}</dd></div>
        <div><dt>{t('兼容范围')}</dt><dd>{current.compatibility}</dd></div>
        <div><dt>{t('权限')}</dt><dd>{current.permissions.join('、') || '—'}</dd></div>
        <div><dt>{t('网络域名')}</dt><dd>{detail.data?.network_domains.join('、') || '—'}</dd></div>
        <div><dt>{t('安装问卷')}</dt><dd>{detail.data?.configuration.join('、') || t('校验安装包后查看。')}</dd></div>
        {detail.data?.data_policy && <div><dt>{t('数据保留')}</dt><dd>{detail.data.data_policy}</dd></div>}
      </dl>
      <PackageLinks item={current} />
      <div className={styles.settingsGrid}>
        {versionPicker}
        <label className={styles.field}>{t('安装作用域')}<SpringSelect value={scope || ''} disabled={!scopes.length || busy}
          onChange={event => setScope(event.target.value as Scope)}>
          {!scopes.length && <option value="">{t('不支持的作用域')}</option>}
          {scopes.map(value => <option key={value} value={value}>{t(scopeLabels[value])}</option>)}
        </SpringSelect></label>
        <label className={styles.field}>{t('绑定作用域')}<SpringSelect value={bindingScope || ''} disabled={!bindingScopes.length || busy}
          onChange={event => setBinding(event.target.value as Scope)}>
          {!bindingScopes.length && <option value="">{t('所有可用作用域已有绑定')}</option>}
          {bindingScopes.map(value => <option key={value} value={value}>{t(scopeLabels[value])}</option>)}
        </SpringSelect></label>
      </div>
      {error != null && <MarketProblem error={error} />}
      <div className={styles.dialogActions}>
        <MarketDismiss disabled={busy}>{t('关闭')}</MarketDismiss>
        <button type="button" className={styles.primaryButton} disabled={busy || !scope || !bindingScope || !canPreview}
          onClick={() => void preview()}>{t(busy ? '正在验证安装包…' : configure ? '预览安装' : '查看安装选项')}</button>
      </div>
    </div>
  </MarketDialog>
}

function LocalImportDialog({ user, file, onClose, onPreview }: {
  user: string; file: File; onClose: () => void; onPreview: (preview: Preview) => void
}) {
  const [bindingScope, setBindingScope] = useState<Scope>('user')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const preview = async () => {
    if (busy) return
    setError(null); setBusy(true)
    try {
      onPreview(await api.previewLocal(user, file, bindingScope))
      onClose()
    } catch (cause) { setError(cause) }
    finally { setBusy(false) }
  }
  return <MarketDialog title={t('导入本地能力包')} onClose={onClose} busy={busy}>
    <form className={styles.dialogBody} onSubmit={event => { event.preventDefault(); void preview() }}>
      <p><code>{file.name}</code></p>
      <label className={styles.field}>{t('绑定作用域')}<SpringSelect value={bindingScope} disabled={busy}
        onChange={event => setBindingScope(event.target.value as Scope)}>
        {(Object.keys(scopeLabels) as Scope[]).map(value => <option key={value} value={value}>{t(scopeLabels[value])}</option>)}
      </SpringSelect></label>
      {error != null && <MarketProblem error={error} />}
      <div className={styles.dialogActions}>
        <MarketDismiss disabled={busy}>{t('取消')}</MarketDismiss>
        <button type="submit" className={styles.primaryButton} disabled={busy}>{t(busy ? '正在验证安装包…' : '预览安装')}</button>
      </div>
    </form>
  </MarketDialog>
}

export function CatalogPages({ user, section, search, onPreview }: {
  user: string; section: 'discover' | 'favorites'; search: string; onPreview: (preview: Preview) => void
}) {
  const [draft, setDraft] = useState('')
  const [filter, setFilter] = useState(initialFilter)
  const [selected, setSelected] = useState<{ item: CatalogEntry; configure: boolean; card: HTMLElement | null } | null>(null)
  const [localFile, setLocalFile] = useState<File | null>(null)
  const [detailRemoved, setDetailRemoved] = useState(false)
  const [catalogLoaded, setCatalogLoaded] = useState(false)
  const fileRef = useRef<HTMLInputElement>(null)
  const queryClient = useQueryClient()
  const favoritesKey = [...api.marketKey(user), 'favorites']
  const discover = section === 'discover'
  const catalog = useQuery({
    queryKey: [...api.marketKey(user), 'catalog', filter],
    queryFn: ({ signal }) => api.getCatalog(user, filter, signal), enabled: discover, retry: false,
  })
  useEffect(() => {
    if (catalog.isSuccess) setCatalogLoaded(true)
  }, [catalog.isSuccess])
  const indexRefresh = useMarketRefresh(user, discover && catalogLoaded)
  const totalPages = catalog.data?.total_pages
  useEffect(() => {
    if (totalPages && filter.page > totalPages) {
      setFilter(current => current === filter ? { ...current, page: totalPages } : current)
    }
  }, [totalPages, filter])
  const favorites = useQuery({
    queryKey: favoritesKey,
    queryFn: ({ signal }) => api.getFavorites(user, signal), enabled: !discover || catalog.isSuccess, retry: false,
  })
  const toggle = useMutation({
    mutationFn: ({ item, saved }: { item: Pick<CatalogEntry, 'source_id' | 'id'>; saved: boolean }) => api.setFavorite(user, item, saved),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: favoritesKey }),
  })
  const setFilters = (value: Partial<CatalogFilters>) => setFilter(current => ({ ...current, page: 1, ...value }))
  const query = discover ? catalog : favorites
  const saved = favorites.data?.favorites || []
  const otherSelected = filter.tags.includes(api.otherTag)
  const rows = discover ? catalog.data?.packages || [] : saved.flatMap(({ package: item }) =>
    item && filter.kinds.every(value => value === item.primary_kind || item.kinds.includes(value))
      && filter.tags.every(value => item.tags.includes(value)) ? [item] : [])
  const missing = discover || filter.kinds.length || filter.tags.length ? [] : saved.filter(row => !row.package)
  return <section className={`${styles.section} ${styles.catalog}`} aria-label={t(discover ? '发现' : '收藏')}>
    <div className={styles.sectionHeading}>
      <div><h2>{t(discover ? '发现能力' : '收藏')}</h2>
        <p>{t(discover ? '按名称、作者或能力类型查找。' : '将感兴趣的能力留到下次。')}</p></div>
      {discover && <>
        <input ref={fileRef} type="file" accept=".zip,application/zip" hidden aria-label={t('选择 ZIP')} onChange={event => {
          const file = event.currentTarget.files?.[0]
          event.currentTarget.value = ''
          if (file) setLocalFile(file)
        }} />
        <div className={styles.inlineActions}>
          <button type="button" aria-label={t('刷新索引源')} aria-busy={indexRefresh.busy}
            disabled={api.marketUnavailable(catalog.error) || indexRefresh.busy}
            onClick={() => { countRefresh(); void indexRefresh.refresh(true) }}>
            <KemoIcon name="refresh" />
            {t(indexRefresh.busy ? '正在刷新…' : '刷新')}
          </button>
          <button type="button" disabled={!catalog.data} onClick={() => fileRef.current?.click()}>
            <KemoIcon name="upload" />{t('导入本地能力包')}</button>
        </div>
      </>}
    </div>
    <div className={styles.filterBox}>
      {discover && <div className={styles.toolbar}>
        <form className={styles.search} role="search" onSubmit={event => { event.preventDefault(); setFilters({ q: draft.trim() }) }}>
          <KemoIcon name="search" size={17} /><input aria-label={t('搜索能力')} placeholder={t('搜索能力')} value={draft}
            onChange={event => {
              setDraft(event.target.value)
              if (!event.target.value) setFilters({ q: '' })
            }} />
          {!!draft && <button type="button" className={styles.iconButton} aria-label={t('清空搜索')} onClick={() => {
            setDraft(''); setFilters({ q: '' })
          }}><KemoIcon name="close" size={15} /></button>}
          <button type="submit">{t('搜索')}</button>
        </form>
        <SpringSelect className={styles.filterSelect} aria-label={t('来源')} value={filter.source}
          onChange={event => setFilters({ source: event.target.value as CatalogFilters['source'] })}>
          <option value="">{t('全部来源')}</option>
          {Object.entries(sourceLabels).map(([key, label]) => <option key={key} value={key}>{t(label)}</option>)}
        </SpringSelect>
        <SpringSelect className={styles.filterSelect} aria-label={t('排序')} value={filter.sort}
          onChange={event => setFilters({ sort: event.target.value as CatalogFilters['sort'] })}>
          {Object.entries(sortOptions).map(([key, label]) => <option key={key} value={key}>{t(label)}</option>)}
        </SpringSelect>
      </div>}
      <div className={styles.filterKinds} role="group" aria-label={t('能力类型')}>
        {api.kinds.map(kind => {
          const [label, icon] = kindMeta[kind]
          const selected = filter.kinds.includes(kind)
          return <button type="button" key={kind} aria-pressed={selected}
            onClick={() => setFilters({ kinds: api.kinds.filter(value => value === kind ? !selected : filter.kinds.includes(value)) })}>
            <KemoIcon name={icon} size={14} />{t(label)}
          </button>
        })}
        <button type="button" aria-pressed={otherSelected} onClick={() => setFilters({ tags: otherSelected ? [] : [api.otherTag] })}>
          <KemoIcon name="tag" size={14} />{t(api.otherTag)}
        </button>
      </div>
      {discover && <label className={styles.check}><input type="checkbox" checked={filter.compatible}
        onChange={event => setFilters({ compatible: event.target.checked })} />{t('仅显示兼容能力')}</label>}
    </div>
    {discover && indexRefresh.error != null && <MarketProblem error={indexRefresh.error} />}
    {discover && indexRefresh.notice && <p className={styles.notice}
      role={indexRefresh.notice.failed ? 'alert' : 'status'}>{t(indexRefresh.notice.message)}</p>}
    {detailRemoved && <p className={styles.notice} role="status">{t('当前索引不再列出')}</p>}
    {toggle.isError && <MarketProblem error={toggle.error} />}
    {discover && favorites.isError && <MarketProblem error={favorites.error} retry={() => void favorites.refetch()} />}
    {(query.isPending || (discover && indexRefresh.busy && !rows.length)) &&
      <p className={styles.muted} role="status">{t('加载中…')}</p>}
    {query.isError && <MarketProblem error={query.error} retry={() => void query.refetch()} />}
    {discover && catalog.data?.source_errors.length ? <div className={styles.caution} role="status">
      <strong>{t('部分索引源暂不可用')}</strong>
      <ul>{catalog.data.source_errors.map(row => <li key={row.source_id}>
        {row.source_name || row.source_id}：{row.message}
        {row.status === 'stale' && <> · {t('正在显示上次成功刷新的内容')}</>}
      </li>)}</ul>
    </div> : null}
    {query.isSuccess && !rows.length && !missing.length && !(discover && indexRefresh.busy) && (discover
      ? <MarketEmpty title={t('没有匹配的能力')}>
        <Link to={marketPath('advanced', search)}>{t('索引源')}</Link>
      </MarketEmpty>
      : <FavoriteEmpty search={search} />)}
    {api.marketUnavailable(query.error) && discover && <MarketEmpty title={t('市场尚未接通')}>
      <Link to={marketPath('about', search)}>{t('查看能力包格式')}</Link>
    </MarketEmpty>}
    {(rows.length > 0 || missing.length > 0) && <CatalogCards>
      {rows.map(item => {
        const favorite = saved.some(row => row.source_id === item.source_id && row.package_id === item.id)
        return <PackageCard key={JSON.stringify([item.source_id, item.id])} item={item} search={search}
          favorite={favorite} favoriteDisabled={!favorites.data || toggle.isPending}
          onOpen={(configure, card) => { setDetailRemoved(false); setSelected({ item, configure, card }) }}
          onFavorite={() => toggle.mutate({ item, saved: favorite })} />
      })}
      {missing.map(row => <article key={JSON.stringify([row.source_id, row.package_id])} className={styles.card}>
        <div className={styles.cardContent}><h3>{row.package_id}</h3>
          <p>{row.source_id} · {t(sourceStateLabel(row.source_state) ?? '来源不可用')}</p>
          <button type="button" disabled={toggle.isPending} onClick={() => toggle.mutate({
            item: { id: row.package_id, source_id: row.source_id }, saved: true,
          })}>{t('取消收藏')}</button>
        </div>
      </article>)}
    </CatalogCards>}
    {discover && (catalog.data?.total_pages ?? 0) > 1 && <div className={styles.pagination}>
      <button type="button" disabled={filter.page <= 1} onClick={() => setFilters({ page: filter.page - 1 })}><KemoIcon name="chevronLeft" />{t('上一页')}</button>
      <span>{filter.page} / {catalog.data!.total_pages}</span>
      <button type="button" disabled={filter.page >= catalog.data!.total_pages} onClick={() => setFilters({ page: filter.page + 1 })}>{t('下一页')}<KemoIcon name="chevronRight" /></button>
    </div>}
    {selected && <PackageDialog user={user} item={selected.item} configure={selected.configure} card={selected.card}
      onMissing={() => { setSelected(null); setDetailRemoved(true) }}
      onClose={() => setSelected(null)} onPreview={onPreview} />}
    {localFile && <LocalImportDialog user={user} file={localFile} onClose={() => setLocalFile(null)} onPreview={onPreview} />}
  </section>
}
