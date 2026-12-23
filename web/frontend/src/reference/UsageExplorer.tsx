import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { getTokenReport } from '../api/client'
import { t } from '../i18n'
import type { RuntimeStatusResponse, UsageDimension, UsageEntry, UsageFilters, UsagePeriod } from '../types/api'
import { SelectionPill } from '../components/SelectionPill'
import { RuntimePending } from './RuntimePending'
import { RuntimeTokens, type LineId } from './RuntimeTokens'
import { fmtThousands as num } from './shared.js'
import styles from './UsageExplorer.module.css'

const periods = { today: '今天', '7d': '近 7 天', '30d': '近 30 天', year: '近一年', all: '全部' } as const
const dimensions = {
  session: '对话空间', turn: '轮次', agent: '子智能体', task: '任务', tool: '工具',
  call: '工具调用', model: '模型', purpose: '用途', request: '请求明细',
} as const
const next: Record<Exclude<UsageDimension, 'request'>, UsageDimension> = {
  session: 'turn', turn: 'request', agent: 'task', task: 'request', tool: 'call',
  call: 'request', model: 'request', purpose: 'request',
}
const purposes: Record<string, string> = {
  conversation: '主对话', subagent: '子智能体', compression: '上下文压缩', decision: '上下文决策',
  market: '能力市场', maintenance: '会话维护', background: '后台任务', tool: '工具调用', legacy: '历史汇总',
}
const short = (id: string) => id.length > 18 ? id.slice(0, 8) + '…' + id.slice(-6) : id
type Chip = { axis: Exclude<UsageDimension, 'request'>; id: string; label: string }

function label(row: UsageEntry, axis: UsageDimension) {
  switch (axis) {
    case 'session': return row.title || row.session_id || t('后台或已删除对话')
    case 'purpose': return t(purposes[row.id] ?? row.id)
    case 'turn': return short(row.id) || t('独立任务')
    case 'task': return [row.agent, short(row.id)].filter(Boolean).join(' · ')
    case 'call': return [row.tool, short(row.id)].filter(Boolean).join(' · ')
    case 'request': return [row.agent, row.tool, row.model || t(purposes[row.purpose ?? ''] || '历史汇总')].filter(Boolean).join(' · ')
    default: return row.id
  }
}

// 请求切换只保留原内容的高度，不混用不同周期、筛选条件或维度的数据。
function ReportSlot({ pending, children, summary = false }: {
  pending: boolean; children: ReactNode; summary?: boolean
}) {
  const ref = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const host = ref.current
    if (!host || pending) return
    const measure = () => host.style.setProperty('--report-height', host.offsetHeight + 'px')
    measure()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(measure)
    observer.observe(host)
    return () => observer.disconnect()
  }, [pending])
  return <div ref={ref} className={styles.slot} data-summary={summary} aria-busy={pending}>
    {children}
  </div>
}

function Options<K extends string>({ items, value, name, onChange }: {
  items: Record<K, string>; value: K; name: string; onChange: (key: K) => void
}) {
  return <div className={`pill-host pill-options ${styles.options}`} role="group" aria-label={t(name)}>
    <SelectionPill value={value} elastic />
    {(Object.keys(items) as K[]).map(id => <button key={id} type="button" aria-pressed={id === value}
      onClick={() => onChange(id)}>{t(items[id])}</button>)}
  </div>
}

function Entry({ item, axis, select }: { item: UsageEntry; axis: UsageDimension; select: (chip: Chip) => void }) {
  const [expanded, setExpanded] = useState(false)
  const title = label(item, axis)
  const time = item.last_seen.slice(0, 19).replace('T', ' ')
  const key = [item.source, item.session_id, axis === 'request' ? short(item.id) : '', time].filter(Boolean).join(' · ')
  const unknown = item.unknown_count > 0 && item.request_count === item.unknown_count
  return <div className={styles.item}>
    <button type="button" className={styles.row} onClick={() => setExpanded(!expanded)} aria-expanded={expanded}>
      <span className={styles.name}><strong title={title}>{title}</strong><small title={key}>{key}</small></span>
      <span className={styles.detail}>{num(item.sent_tokens)}</span>
      <span className={styles.detail}>{num(item.received_tokens)}</span>
      <span className={styles.detail}>{item.cache_base ? item.cache_rate.toFixed(1) + '%' : '—'}</span>
      <span>{num(item.request_count)} / {num(item.tool_count)}</span>
      <strong>{unknown ? '—' : num(item.total_tokens)}</strong>
      <span aria-hidden className={styles.chevron}>›</span>
    </button>
    {expanded && <div className={styles.more}>
      <div className={styles.identity}>{item.id || title}</div>
      {axis === 'request' && <div className={styles.trace}>
        {item.purpose && <span>{t(purposes[item.purpose] ?? item.purpose)}</span>}
        {item.session_id && <span title={item.session_id}>{t('对话空间')} · {item.title || item.session_id}</span>}
        {item.integration_id && <span title={item.integration_id}>{t('轮次')} · {short(item.integration_id)}</span>}
        {item.task_id && <span title={item.task_id}>{t('任务')} · {short(item.task_id)}</span>}
        {item.call_key && <span title={item.call_key}>{t('工具调用')} · {short(item.call_key)}</span>}
      </div>}
      <div className={styles.numbers}>
        <span>{t('发送')} <b>{num(item.sent_tokens)}</b></span>
        <span>{t('接收')} <b>{num(item.received_tokens)}</b></span>
        {Boolean(item.reasoning_tokens) && <span>{t('推理 Token')} <b>{num(item.reasoning_tokens!)}</b></span>}
        <span>{t('缓存 Token')} <b>{num(item.cached_tokens)}</b></span>
        <span>{t('缓存命中率')} <b>{item.cache_base ? item.cache_rate.toFixed(2) + '%' : '—'}</b></span>
        {item.estimated_count > 0 && <span className="badge badge-warning">{t('含估算值')}</span>}
        {item.unknown_count > 0 && <span className="badge badge-warning">{t('用量未知')} {item.unknown_count}</span>}
        {item.state === 'partial' && <span className="badge">{t('部分回报')}</span>}
        {axis !== 'request' && <button type="button" className="btn btn-outline btn-sm"
          onClick={() => select({ axis, id: item.id, label: title })}>{t('筛选此项')} ›</button>}
      </div>
    </div>}
  </div>
}

export function UsageExplorer({ user, sessionId = '', tokens, initial, current = false, summaryOnly = false }: {
  user: string; sessionId?: string; tokens?: RuntimeStatusResponse['tokens']; initial?: LineId; current?: boolean; summaryOnly?: boolean
}) {
  const own: Chip = { axis: 'session', id: JSON.stringify(['web', sessionId]), label: t('当前对话空间') }
  const [period, setPeriod] = useState<UsagePeriod>(current ? 'all' : 'today')
  const [axis, setAxis] = useState<UsageDimension>(current ? 'turn' : 'session')
  const [chips, setChips] = useState<Chip[]>(current && sessionId ? [own] : [])
  const [page, setPage] = useState(1)
  const filters: UsageFilters = Object.fromEntries(chips.map(chip => [chip.axis, chip.id]))
  const scope = JSON.stringify([user, sessionId, period, filters])
  const query = useQuery({
    queryKey: ['runtime-status', user, sessionId, 'usage-ledger', period, axis, filters, page],
    queryFn: ({ signal }) => getTokenReport(user, period, axis, filters, page, signal),
    refetchInterval: period === 'today' ? 30_000 : false,
    meta: { scope }, gcTime: 0, retry: false, refetchOnWindowFocus: false,
    placeholderData: (previous, previousQuery) => previousQuery?.meta?.scope === scope ? previous : undefined,
  })
  const data = query.isPlaceholderData ? undefined : query.data
  const summary = query.data?.tokens ?? (period === 'today' && !chips.length ? tokens : undefined)
  const choose = (key: UsageDimension) => { setPage(1); setAxis(key) }
  const select = (chip: Chip) => {
    setChips([...chips.filter(c => c.axis !== chip.axis), chip])
    choose(next[chip.axis])
  }
  const clear = () => { setChips([]); choose('session') }
  const toggleSession = () => {
    if (filters.session === own.id) clear()
    else { setChips([own]); choose('turn') }
  }
  const error = query.isError && <div role="alert">
    {t(data ? '刷新失败，当前显示上次成功读取的数据。' : '读取失败')}{' '}
    <button className="btn btn-outline btn-sm" type="button" onClick={() => void query.refetch()}>{t('重试')}</button>
  </div>
  return <div className={styles.explorer}>
    <div className={styles.controls}>
      <Options items={periods} name="统计周期" value={period} onChange={key => { setPage(1); setPeriod(key) }} />
      {!summaryOnly && sessionId && <button type="button" className={styles.scope} aria-pressed={filters.session === own.id}
        onClick={toggleSession}>
        {t('当前对话空间')}</button>}
      {query.data && <span className={styles.retention}>{query.data.retention_days
        ? t('保留 {days} 天', { days: query.data.retention_days }) : t('长期保留')}</span>}
    </div>
    {!summaryOnly && chips.length > 0 && <div className={styles.chips}>{chips.map(chip =>
      <button key={chip.axis} type="button" onClick={() => {
        setChips(chips.filter(c => c.axis !== chip.axis)); choose(chip.axis)
      }}><span>{t(dimensions[chip.axis])} · {chip.label}</span> ×</button>)}
      <button type="button" onClick={clear}>{t('清除筛选')}</button>
    </div>}
    {(summary || query.isPending) && <ReportSlot summary pending={!summary}>
      {summary ? <RuntimeTokens key={scope} tokens={summary} initial={initial} /> : <RuntimePending key={scope} />}
    </ReportSlot>}
    {summaryOnly ? error : <section className={'card card-pad ' + styles.breakdown} aria-busy={query.isFetching}>
      <Options items={dimensions} name="统计维度" value={axis} onChange={choose} />
      {(axis === 'tool' || axis === 'call') && <div className={styles.caption}>{t('仅统计工具直接发起的模型请求；普通工具只计次数。')}</div>}
      {error}
      <ReportSlot pending={query.isPlaceholderData || query.isPending}>
        {query.isPending && <RuntimePending />}
        {query.isPlaceholderData && <div className={styles.skeleton} aria-hidden="true">
          {query.data?.rows.map(row => <span key={row.id} />)}
        </div>}
        {data && <>
          <div className={styles.row} aria-hidden>
            <span>{t(dimensions[axis])}</span><span className={styles.detail}>{t('发送')}</span>
            <span className={styles.detail}>{t('接收')}</span><span className={styles.detail}>{t('缓存命中率')}</span>
            <span>{t('请求')} / {t('工具')}</span><span>{t('总 Token')}</span><span />
          </div>
          {!data.rows.length && <div className={styles.empty}>{t('无数据')}</div>}
          {data.rows.map(item => <Entry key={axis + ':' + page + ':' + item.id} axis={axis} item={item} select={select} />)}
          {(page > 1 || data.more) && <div className={styles.pages}>
            <button className="btn btn-outline btn-sm" type="button" disabled={page === 1} onClick={() => setPage(page - 1)}>{t('上一页')}</button>
            <span>{page}</span>
            <button className="btn btn-outline btn-sm" type="button" disabled={!data.more} onClick={() => setPage(page + 1)}>{t('下一页')}</button>
          </div>}
        </>}
      </ReportSlot>
    </section>}
  </div>
}
