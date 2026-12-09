import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { DocumentMarkdown } from '../components/DocumentMarkdown'
import { t, useLanguage } from '../i18n'
import { KemoIcon } from '../reference/ReferenceIcon'
import * as api from './api'
import type { CatalogEntry, CatalogFilters, Kind, Preview, Scope } from './api'
import { availableScopes, FavoriteEmpty, kindMeta, MarketDate, MarketDialog, MarketEmpty, MarketProblem, marketPath, scopeLabels } from './shared'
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
  return <div ref={ref} className={styles.cards}>{children}</div>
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
  item: CatalogEntry; favorite: boolean; favoriteDisabled: boolean; onFavorite: () => void; onOpen: (configure: boolean) => void; search: string
}) {
  const [, icon] = kindMeta[item.primary_kind]
  const number = useLanguage()
  const action = packageAction(item)
  return <article className={styles.card}>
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
      <h3><button type="button" title={item.name} onClick={() => onOpen(false)}><span>{item.name}</span></button></h3>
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
      {action === '已安装' || action === '更新' ? <Link className={styles.button} to={marketPath('installed', search)}>{t(action)}</Link>
        : <button type="button" disabled={action !== '安装' && action !== '查看方法'} onClick={() => onOpen(true)}>{t(action)}</button>}
    </div>
  </article>
}

function PackageDialog({ user, item, configure, onClose, onPreview }: {
  user: string; item: CatalogEntry; configure: boolean; onClose: () => void; onPreview: (preview: Preview) => void
}) {
  const [version, setVersion] = useState(item.version)
  const [wantedScope, setScope] = useState<Scope | ''>('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const detail = useQuery({
    queryKey: [...api.marketKey(user), 'package', item.source_id, item.id],
    queryFn: ({ signal }) => api.getPackage(user, item.source_id, item.id, signal), retry: false,
  })
  const current = [detail.data?.package, ...(detail.data?.versions || []), item]
    .find(value => value?.version === version) || item
  const versions = [...new Set([item.version, detail.data?.package.version, ...(detail.data?.versions.map(value => value.version) || [])]
    .filter((value): value is string => value !== undefined))]
  const scopes = availableScopes(current.primary_kind, current.supported_scopes)
  const scope = wantedScope && scopes.includes(wantedScope) ? wantedScope : scopes[0]
  const method = useQuery({
    queryKey: [...api.marketKey(user), 'method', current.source_id, current.id, current.version],
    queryFn: ({ signal }) => api.getMethod(user, current, signal),
    enabled: packageAction(current) === '查看方法', retry: false,
  })
  const versionPicker = <label className={styles.field}>{t('版本')}<select value={version} disabled={busy}
    onChange={event => { setVersion(event.target.value); setScope(''); setError(null) }}>
    {versions.map(value => <option key={value} value={value}>v{value}</option>)}
  </select></label>
  const preview = async () => {
    if (!scope || busy || packageAction(current) !== '安装') return
    setBusy(true); setError(null)
    try {
      const result = await api.previewPackage(user, current, scope)
      onPreview(result)
      onClose()
    } catch (cause) { setError(cause) }
    finally { setBusy(false) }
  }
  if (current.method) return <MarketDialog title={current.name} onClose={onClose}>
    <div className={styles.dialogBody}>
      <PackageTags item={current} />
      <p className={styles.caution}>{t('仅预览第三方方法，不安装或执行。')}</p>
      {versionPicker}
      {detail.isError && <MarketProblem error={detail.error} retry={() => void detail.refetch()} />}
      {packageAction(current) !== '查看方法' ? <p className={styles.muted}>{t(packageAction(current))}</p>
        : method.isPending ? <p className={styles.muted} role="status">{t('加载中…')}</p>
          : method.isError ? <MarketProblem error={method.error} retry={() => void method.refetch()} />
            : <>
              <pre className={styles.methodDocument}>{method.data.text}</pre>
              <dl className={styles.facts}><div><dt>SHA-256</dt><dd><code>{method.data.sha256}</code></dd></div></dl>
            </>}
    </div>
  </MarketDialog>
  return <MarketDialog title={current.name} onClose={onClose} busy={busy}>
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
        <label className={styles.field}>{t('安装作用域')}<select value={scope || ''} disabled={!scopes.length || busy}
          onChange={event => setScope(event.target.value as Scope)}>
          {!scopes.length && <option value="">{t('不支持的作用域')}</option>}
          {scopes.map(value => <option key={value} value={value}>{t(scopeLabels[value])}</option>)}
        </select></label>
      </div>
      {error != null && <MarketProblem error={error} />}
      <div className={styles.dialogActions}>
        <button type="button" disabled={busy} onClick={onClose}>{t('关闭')}</button>
        <button type="button" className={styles.primaryButton} disabled={busy || !scope || packageAction(current) !== '安装'}
          onClick={() => void preview()}>{t(busy ? '正在验证安装包…' : configure ? '预览安装' : '查看安装选项')}</button>
      </div>
    </div>
  </MarketDialog>
}

function FilterKinds({ value, onChange }: { value: Kind[]; onChange: (value: Kind[]) => void }) {
  return <div className={styles.filterKinds} role="group" aria-label={t('能力类型')}>
    {(Object.keys(kindMeta) as Kind[]).map(kind => {
      const [label, icon] = kindMeta[kind]
      const selected = value.includes(kind)
      return <button type="button" key={kind} aria-pressed={selected} onClick={() => onChange(api.kinds
        .filter(entry => entry === kind ? !selected : value.includes(entry)))}><KemoIcon name={icon} size={14} />{t(label)}</button>
    })}
  </div>
}

export function CatalogPages({ user, section, search, onPreview }: {
  user: string; section: 'discover' | 'favorites'; search: string; onPreview: (preview: Preview) => void
}) {
  const [draft, setDraft] = useState('')
  const [filter, setFilter] = useState(initialFilter)
  const [selected, setSelected] = useState<{ item: CatalogEntry; configure: boolean } | null>(null)
  const [localBusy, setLocalBusy] = useState(false)
  const [localError, setLocalError] = useState<unknown>(null)
  const fileRef = useRef<HTMLInputElement>(null)
  const queryClient = useQueryClient()
  const favoritesKey = [...api.marketKey(user), 'favorites']
  const discover = section === 'discover'
  const catalog = useQuery({
    queryKey: [...api.marketKey(user), 'catalog', filter],
    queryFn: ({ signal }) => api.getCatalog(user, filter, signal), enabled: discover, retry: false,
  })
  const favorites = useQuery({
    queryKey: favoritesKey,
    queryFn: ({ signal }) => api.getFavorites(user, signal), enabled: !discover || catalog.isSuccess, retry: false,
  })
  const toggle = useMutation({
    mutationFn: ({ item, saved }: { item: Pick<CatalogEntry, 'source_id' | 'id'>; saved: boolean }) => api.setFavorite(user, item, saved),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: favoritesKey }),
  })
  const readLocal = async (file: File) => {
    setLocalError(null); setLocalBusy(true)
    try { onPreview(await api.previewLocal(user, file)) }
    catch (cause) { setLocalError(cause) }
    finally { setLocalBusy(false) }
  }
  const setFilters = (value: Partial<CatalogFilters>) => setFilter(current => ({ ...current, page: 1, ...value }))
  const query = discover ? catalog : favorites
  const saved = favorites.data?.favorites || []
  const tags = [...new Set(discover ? catalog.data?.available_tags || []
    : saved.flatMap(row => row.package?.tags || []))]
  const tagOptions = tags.filter(value => value !== api.otherTag && !filter.tags.includes(value))
  const otherSelected = filter.tags.includes(api.otherTag)
  const toggleTag = (tag: string) => setFilter(current => ({
    ...current, page: 1, tags: current.tags.includes(tag) ? current.tags.filter(value => value !== tag) : [...current.tags, tag],
  }))
  const rows = discover ? catalog.data?.packages || [] : saved.flatMap(({ package: item }) =>
    item && filter.kinds.every(value => value === item.primary_kind || item.kinds.includes(value))
      && filter.tags.every(value => item.tags.includes(value)) ? [item] : [])
  const missing = discover || filter.kinds.length || filter.tags.length ? [] : saved.filter(row => !row.package)
  return <section className={`${styles.section} ${styles.catalog}`} aria-label={t(discover ? '发现' : '收藏')}>
    <div className={styles.sectionHeading}>
      <div><h2>{t(discover ? '发现能力' : '收藏')}</h2>
        <p>{t(discover ? '按名称、作者或能力类型查找。' : '将感兴趣的能力留到下次。')}</p></div>
      {discover && <>
        <input ref={fileRef} type="file" accept=".zip,application/zip" hidden aria-label={t('导入本地能力包')} onChange={event => {
          const file = event.currentTarget.files?.[0]
          event.currentTarget.value = ''
          if (file) void readLocal(file)
        }} />
        <button type="button" disabled={!catalog.data || localBusy} onClick={() => fileRef.current?.click()}>
          <KemoIcon name="upload" />{t(localBusy ? '正在验证安装包…' : '导入本地能力包')}</button>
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
        <select className={styles.filterSelect} aria-label={t('来源')} value={filter.source}
          onChange={event => setFilters({ source: event.target.value as CatalogFilters['source'] })}>
          <option value="">{t('全部来源')}</option>
          {Object.entries(sourceLabels).map(([key, label]) => <option key={key} value={key}>{t(label)}</option>)}
        </select>
        <select className={styles.filterSelect} aria-label={t('排序')} value={filter.sort}
          onChange={event => setFilters({ sort: event.target.value as CatalogFilters['sort'] })}>
          {Object.entries(sortOptions).map(([key, label]) => <option key={key} value={key}>{t(label)}</option>)}
        </select>
      </div>}
      <div className={styles.filterKinds}>
        <FilterKinds value={filter.kinds} onChange={kinds => setFilters({ kinds })} />
        <div className={styles.tagFilters} role="group" aria-label={t('能力标签')}>
          <button type="button" aria-pressed={otherSelected} disabled={!otherSelected && filter.tags.length >= 20}
            onClick={() => toggleTag(api.otherTag)}><KemoIcon name="tag" size={14} />{t(api.otherTag)}</button>
          {filter.tags.filter(tag => tag !== api.otherTag).map(tag => <button key={tag} type="button" aria-pressed="true"
            onClick={() => toggleTag(tag)}>{tag}<KemoIcon name="close" size={13} /></button>)}
          {(tagOptions.length > 0 || filter.tags.some(tag => tag !== api.otherTag)) &&
            <select className={styles.filterSelect} aria-label={t('添加标签')} value="" disabled={filter.tags.length >= 20 || !tagOptions.length}
              onChange={event => { if (event.target.value) toggleTag(event.target.value) }}>
              <option value="">{t('添加标签')}</option>
              {tagOptions.map(tag => <option key={tag} value={tag}>{tag}</option>)}
            </select>}
        </div>
      </div>
      {discover && <label className={styles.check}><input type="checkbox" checked={filter.compatible}
        onChange={event => setFilters({ compatible: event.target.checked })} />{t('仅显示兼容能力')}</label>}
    </div>
    {localError != null && <MarketProblem error={localError} />}
    {toggle.isError && <MarketProblem error={toggle.error} />}
    {discover && favorites.isError && <MarketProblem error={favorites.error} retry={() => void favorites.refetch()} />}
    {query.isPending ? <p className={styles.muted} role="status">{t('加载中…')}</p> : null}
    {query.isError && <MarketProblem error={query.error} retry={() => void query.refetch()} />}
    {discover && catalog.data?.source_errors.length ? <div className={styles.caution} role="status">
      <strong>{t('部分索引源暂不可用')}</strong>
      <ul>{catalog.data.source_errors.map(row => <li key={row.source_id}>{row.source_name || row.source_id}：{row.message}</li>)}</ul>
    </div> : null}
    {query.isSuccess && !rows.length && !missing.length && (discover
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
          onOpen={configure => setSelected({ item, configure })}
          onFavorite={() => toggle.mutate({ item, saved: favorite })} />
      })}
      {missing.map(row => <article key={JSON.stringify([row.source_id, row.package_id])} className={styles.card}>
        <div className={styles.cardContent}><h3>{row.package_id}</h3><p>{row.source_id} · {t('来源不可用')}</p>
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
    {selected && <PackageDialog user={user} item={selected.item} configure={selected.configure}
      onClose={() => setSelected(null)} onPreview={onPreview} />}
  </section>
}
