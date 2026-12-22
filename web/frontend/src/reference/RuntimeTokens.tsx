import { useId, useState } from 'react'
import { SelectionPill } from '../components/SelectionPill'
import { CountUp } from '../components/MetricMotion'
import { UsageArc } from '../components/UsageArc'
import { ReferenceIcon } from '../components/KemoIcon'
import { t as tr } from '../i18n'
import type { RuntimeStatusResponse } from '../types/api'
import { fmtThousands as number } from './shared.js'
import styles from './RuntimeTokens.module.css'

type Tokens = RuntimeStatusResponse['tokens']
const hours = Array.from({ length: 24 }, (_, i) => String(i).padStart(2, '0'))
const time = (hour: number) => hours[hour] + ':00'
const position = (i: number, size: number) => size === 1 ? 50 : i / (size - 1) * 100
const isHourly = (tokens: Tokens) => !tokens.unit || tokens.unit === 'hour'
const stamp = (tokens: Tokens, i: number) => isHourly(tokens) ? time(i) : tokens.labels?.[i] ?? String(i + 1)

function scale(max: number) {
  const minStep = Math.max(1, max / 4)
  const unit = 10 ** Math.floor(Math.log10(minStep))
  return [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].map(n => Math.ceil(n * unit)).find(n => n >= minStep)! * 4
}

// 同向相邻斜率取调和平均，峰谷切线水平，避免插值虚增峰值或跌破零。
function curve(y: number[]) {
  const x = (i: number) => position(i, y.length)
  const slopes = y.map((v, i) => {
    const a = v - y[i - 1]
    const b = y[i + 1] - v
    return a * b > 0 ? 2 * a * b / (a + b) : 0
  })
  return y.map((v, i) => i === 0 ? 'M' + x(0) + ' ' + v :
    'C' + x(i - 2 / 3) + ' ' + (y[i - 1] + slopes[i - 1] / 3) + ' ' +
    x(i - 1 / 3) + ' ' + (v - slopes[i] / 3) + ' ' + x(i) + ' ' + v).join(' ')
}

function HourDetails({ tokens, index, below, focus }: { tokens: Tokens; index: number; below: boolean; focus?: LineId }) {
  const hour = tokens.hourly?.[index]
  const total = tokens.trend[index]
  const share = tokens.total_tokens ? (total / tokens.total_tokens * 100).toFixed(1) + '%' : '—'
  const base = hour?.cache_base ?? hour?.sent_tokens
  const rate = hour && base ? (hour.cached_tokens / base * 100).toFixed(1) + '%' : '—'
  const left = position(index, tokens.trend.length)
  return <div role="tooltip" className={styles.tooltip} data-below={below}
    style={{ left: 'clamp(0px, ' + left + '% ' + (left < 50 ? '+ 14px' : '- var(--tip-width) - 14px') + ', 100% - var(--tip-width))' }}>
    <div className={styles.stamp}>{isHourly(tokens) ? tokens.date + ' · ' + time(index) + '–' + hours[index] + ':59' : stamp(tokens, index)}</div>
    <strong>{number(total)} Tokens</strong>
    <dl>
      {hour && <>
        <dt>{tr('发送')}</dt><dd data-focused={focus === 'sent_tokens'}>{number(hour.sent_tokens)}</dd>
        <dt>{tr('接收')}</dt><dd data-focused={focus === 'received_tokens'}>{number(hour.received_tokens)}</dd>
        <dt>{tr('缓存 Token')}</dt><dd data-focused={focus === 'cached_tokens'}>{number(hour.cached_tokens)}</dd>
        <dt>{tr('缓存命中率')}</dt><dd>{rate}</dd>
        <dt>{tr('请求')}</dt><dd>{number(hour.request_count)}</dd>
      </>}
      <dt>{tr(isHourly(tokens) ? '当日占比' : '区间占比')}</dt><dd>{share}</dd>
    </dl>
  </div>
}

const series = [
  { id: 'total', label: '总 Token', color: 'var(--meter-start)' },
  { id: 'sent_tokens', label: '发送', color: 'var(--success)' },
  { id: 'received_tokens', label: '接收', color: 'var(--warning)' },
  { id: 'cached_tokens', label: '缓存 Token', color: 'var(--meter-end)' },
] as const
export type LineId = typeof series[number]['id']

function Trend({ tokens, initial }: { tokens: Tokens; initial?: LineId }) {
  const [focus, setFocus] = useState<LineId | undefined>(initial)
  const [active, setActive] = useState<number | null>(null)
  const gradient = useId()
  const totals = tokens.trend
  const x = (i: number) => position(i, totals.length)
  const title = tr(isHourly(tokens) ? '24 小时趋势' : tokens.unit === 'day' ? '每日趋势' : tokens.unit === 'month' ? '月度趋势' : '年度趋势')
  const ticks = isHourly(tokens) ? hours : (tokens.labels ?? []).map(label => tokens.unit === 'day' ? label.slice(5) : label)
  if (!totals.length) return <div className="runtime-muted">{tr('无数据')}</div>
  const hourly = tokens.hourly?.slice(0, totals.length)
  const lines = series.flatMap(({ id, label, color }) => {
    const points = id === 'total' ? totals : hourly?.map(hour => hour?.[id])
    return points?.length === totals.length && points.every(Number.isFinite)
      ? [{ id, label, color, points }] : []
  })
  const selected = lines.find(line => line.id === focus)
  const primary = selected ?? lines[0]
  if (!primary) return <div className="runtime-muted">{tr('无数据')}</div>
  const values = primary.points
  const high = Math.max(...values)
  const ceiling = scale(Math.max(...lines.flatMap(line => line.points)))
  const project = (n: number) => 100 - n / ceiling * 100
  const y = values.map(project)
  const path = curve(y)
  const last = y.length - 1
  const index = Math.min(active ?? 0, last)
  return <div className={'runtime-token-chart ' + styles.chart}>
    <div className={styles.line}>
      <div className="section-title"><ReferenceIcon name="activity" small />{title}</div>
      <span>{tr('最高')} {number(high)} · {tr('最低')} {number(Math.min(...values))} Tokens</span>
    </div>
    {lines.length > 1 && <div className={`pill-host pill-options ${styles.legend}`} role="group" aria-label={title}>
      <SelectionPill value={selected?.id ?? ''} elastic />
      {lines.map(line => <button type="button" key={line.id} aria-pressed={line === selected}
        onClick={() => setFocus(line === selected ? undefined : line.id)}>
        <i style={{ backgroundColor: line.color }} />{tr(line.label)}
      </button>)}
    </div>}
    <div className={styles.axes}>
      <div className={styles.scale}>{[4, 3, 2, 1, 0].map(i => <span key={i}>{number(i * ceiling / 4)}</span>)}</div>
      <div className={styles.plot} role="slider" tabIndex={0} aria-label={title}
        aria-valuemin={0} aria-valuemax={last} aria-valuenow={index}
        aria-valuetext={stamp(tokens, index) + ' · ' + (selected ? tr(selected.label) + ' ' : '') + number(values[index]) + ' Tokens'}
        onPointerMove={point} onPointerDown={point} onPointerLeave={event => { if (event.pointerType !== 'touch') setActive(null) }}
        onPointerCancel={() => setActive(null)} onFocus={() => setActive(i => i ?? 0)} onBlur={() => setActive(null)}
        onKeyDown={event => {
          const next: Record<string, number | null> = { ArrowRight: index + 1, ArrowUp: index + 1,
            ArrowLeft: index - 1, ArrowDown: index - 1, Home: 0, End: last, Escape: null }
          if (!Object.hasOwn(next, event.key) || (event.key === 'Escape' && active === null)) return
          event.preventDefault()
          const value = next[event.key]
          setActive(value === null ? null : Math.min(last, Math.max(0, value)))
        }}>
        <svg width="100%" height="100%" style={{ color: primary.color }} role="img"
          aria-label={selected ? title + ' · ' + tr(selected.label) : isHourly(tokens) ? tr('今日按小时 Token 总量趋势') : title}>
          <defs><linearGradient id={gradient} x1="0" y1="0" x2="0" y2="1">
            <stop stopColor="currentColor" stopOpacity=".16" /><stop offset="100%" stopColor="currentColor" stopOpacity=".015" />
          </linearGradient></defs>
          {[0, 25, 50, 75, 100].map(n => <line key={n} x2="100%" y1={n + '%'} y2={n + '%'}
            stroke="var(--border)" strokeDasharray={n === 100 ? undefined : '3 5'} />)}
          <svg viewBox="0 0 100 100" preserveAspectRatio="none" overflow="visible">
            <path d={path + ' L' + x(last) + ' 100 L' + x(0) + ' 100 Z'} fill={'url(#' + gradient + ')'} />
            {lines.map(line => <path key={line.id}
              className={styles.curve} data-series={line.id} data-focused={line === selected}
              opacity={selected && line !== selected ? .12 : 1}
              d={line === primary ? path : curve(line.points.map(project))} fill="none"
              stroke={line.color} strokeWidth={line === primary ? 2.5 : 1.7} vectorEffect="non-scaling-stroke" />)}
          </svg>
          {active !== null && <line x1={x(index) + '%'} x2={x(index) + '%'} y2="100%" stroke="currentColor" opacity=".4" />}
          {y.map((v, i) => <circle key={i} cx={x(i) + '%'} cy={v + '%'} r={active === i ? 5 : 2.5}
            style={{ animationDelay: 270 + 16 * Math.min(i, 23) + 'ms' }}
            fill={active === i ? 'currentColor' : 'var(--bg-surface)'} stroke="currentColor" strokeWidth="1.5" />)}
        </svg>
        <div className={styles.ticks}>{ticks.map((label, i) => {
          const step = Math.ceil(ticks.length / 8)
          if (!isHourly(tokens) && i !== last && (i % step !== 0 || last - i < step * .6)) return null
          return <span key={label} style={{ left: x(i) + '%' }}>{label}</span>
        })}</div>
        {active !== null && <HourDetails tokens={tokens} focus={selected?.id} index={index} below={y[index] < 50} />}
      </div>
    </div>
  </div>

  function point(event: React.PointerEvent<HTMLDivElement>) {
    const rect = event.currentTarget.getBoundingClientRect()
    const nearest = Math.round((event.clientX - rect.left) / rect.width * last)
    setActive(nearest >= 0 && nearest <= last ? nearest : null)
  }
}

export function RuntimeTokens({ tokens, initial }: { tokens: Tokens; initial?: LineId }) {
  const metrics = [
    [tr('发送'), tokens.sent_tokens], [tr('接收'), tokens.received_tokens],
    [tr('缓存 Token'), tokens.cached_tokens],
  ] as const
  return <div className={styles.stack}>
    <section className={'card card-pad token-summary ' + styles.summary}>
      <div className={styles.total}>
        <div>{tokens.start && tokens.start !== tokens.date ? tokens.start + ' – ' : ''}{tokens.date} · {tokens.timezone}</div>
        <strong title={tr('合计')}><CountUp value={tokens.total_tokens} label={number(tokens.total_tokens)} /> <small>Tokens</small></strong>
        <div>{tr('请求')} {number(tokens.request_count)}
          {Boolean(tokens.tool_count) && <> · {tr('工具调用')} {number(tokens.tool_count!)}</>}
          {Boolean(tokens.unknown_count) && <span className="badge badge-warning">{tr('用量未知')} {tokens.unknown_count}</span>}
          {tokens.estimated && <span className="badge badge-warning">{tr('含估算值')}</span>}
        </div>
      </div>
      <dl className={styles.metrics}>{metrics.map(([label, value]) => <div key={label}>
        <dt>{label}</dt><dd><CountUp value={value} label={number(value)} /></dd>
      </div>)}</dl>
      <div className={styles.dial}>
        <UsageArc percent={tokens.cache_rate} />
        <strong>{tokens.cache_base === 0 ? '—' : tokens.cache_rate.toFixed(1) + '%'}</strong>
        <span>{tr('缓存命中')}</span>
      </div>
    </section>
    <section className="card card-pad"><Trend tokens={tokens} initial={initial} /></section>
  </div>
}
