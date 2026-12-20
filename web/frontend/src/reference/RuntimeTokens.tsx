import { useId, useState } from 'react'
import { UsageArc } from '../components/UsageArc'
import { ReferenceIcon } from '../components/KemoIcon'
import { t as tr } from '../i18n'
import type { RuntimeStatusResponse } from '../types/api'
import { fmtThousands as number } from './shared.js'
import styles from './RuntimeTokens.module.css'

type Tokens = RuntimeStatusResponse['tokens']
const hours = Array.from({ length: 24 }, (_, i) => String(i).padStart(2, '0'))
const time = (hour: number) => hours[hour] + ':00'
const x = (i: number) => i / 23 * 100

function scale(max: number) {
  const minStep = Math.max(1, max / 4)
  const unit = 10 ** Math.floor(Math.log10(minStep))
  return [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].map(n => Math.ceil(n * unit)).find(n => n >= minStep)! * 4
}

// 同向相邻斜率取调和平均，峰谷切线水平，避免插值虚增峰值或跌破零。
function curve(y: number[]) {
  const slopes = y.map((v, i) => {
    const a = v - y[i - 1]
    const b = y[i + 1] - v
    return a * b > 0 ? 2 * a * b / (a + b) : 0
  })
  return y.map((v, i) => i === 0 ? 'M0 ' + v :
    'C' + x(i - 2 / 3) + ' ' + (y[i - 1] + slopes[i - 1] / 3) + ' ' +
    x(i - 1 / 3) + ' ' + (v - slopes[i] / 3) + ' ' + x(i) + ' ' + v).join(' ')
}

function HourDetails({ tokens, index, below }: { tokens: Tokens; index: number; below: boolean }) {
  const hour = tokens.hourly?.[index]
  const total = tokens.trend[index]
  const share = tokens.total_tokens ? (total / tokens.total_tokens * 100).toFixed(1) + '%' : '—'
  const rate = hour?.sent_tokens ? (hour.cached_tokens / hour.sent_tokens * 100).toFixed(1) + '%' : '—'
  return <div role="tooltip" className={styles.tooltip} data-below={below}
    style={{ left: 'clamp(0px, ' + x(index) + '% ' + (index < 12 ? '+ 14px' : '- var(--tip-width) - 14px') + ', 100% - var(--tip-width))' }}>
    <div className={styles.stamp}>{tokens.date} · {time(index)}–{hours[index]}:59</div>
    <strong>{number(total)} Tokens</strong>
    <dl>
      {hour && <>
        <dt>{tr('发送')}</dt><dd>{number(hour.sent_tokens)}</dd>
        <dt>{tr('接收')}</dt><dd>{number(hour.received_tokens)}</dd>
        <dt>{tr('缓存 Token')}</dt><dd>{number(hour.cached_tokens)}</dd>
        <dt>{tr('缓存命中率')}</dt><dd>{rate}</dd>
        <dt>{tr('请求')}</dt><dd>{number(hour.request_count)}</dd>
      </>}
      <dt>{tr('当日占比')}</dt><dd>{share}</dd>
    </dl>
  </div>
}

function Trend({ tokens }: { tokens: Tokens }) {
  const [active, setActive] = useState<number | null>(null)
  const gradient = useId()
  const values = tokens.trend.slice(0, 24)
  if (!values.length) return <div className="runtime-muted">{tr('无数据')}</div>
  const high = Math.max(...values)
  const ceiling = scale(high)
  const y = values.map(n => 100 - n / ceiling * 100)
  const path = curve(y)
  const last = y.length - 1
  const index = Math.min(active ?? 0, last)
  return <div className={'runtime-token-chart ' + styles.chart}>
    <div className={styles.line}>
      <div className="section-title"><ReferenceIcon name="activity" small />{tr('24 小时趋势')}</div>
      <span>{tr('最高')} {number(high)} · {tr('最低')} {number(Math.min(...values))} Tokens</span>
    </div>
    <div className={styles.axes}>
      <div className={styles.scale}>{[4, 3, 2, 1, 0].map(i => <span key={i}>{number(i * ceiling / 4)}</span>)}</div>
      <div className={styles.plot} role="slider" tabIndex={0} aria-label={tr('24 小时趋势')}
        aria-valuemin={0} aria-valuemax={last} aria-valuenow={index}
        aria-valuetext={time(index) + ' · ' + number(values[index]) + ' Tokens'}
        onPointerMove={point} onPointerDown={point} onPointerLeave={event => { if (event.pointerType !== 'touch') setActive(null) }}
        onPointerCancel={() => setActive(null)} onFocus={() => setActive(i => i ?? 0)} onBlur={() => setActive(null)}
        onKeyDown={event => {
          const next: Record<string, number | null> = { ArrowRight: index + 1, ArrowUp: index + 1,
            ArrowLeft: index - 1, ArrowDown: index - 1, Home: 0, End: last, Escape: null }
          if (!Object.hasOwn(next, event.key)) return
          event.preventDefault()
          const value = next[event.key]
          setActive(value === null ? null : Math.min(last, Math.max(0, value)))
        }}>
        <svg width="100%" height="100%" role="img" aria-label={tr('今日按小时 Token 总量趋势，完整数据见下方表格')}>
          <defs><linearGradient id={gradient} x1="0" y1="0" x2="0" y2="1">
            <stop stopColor="currentColor" stopOpacity=".16" /><stop offset="100%" stopColor="currentColor" stopOpacity=".015" />
          </linearGradient></defs>
          {[0, 25, 50, 75, 100].map(n => <line key={n} x2="100%" y1={n + '%'} y2={n + '%'}
            stroke="var(--border)" strokeDasharray={n === 100 ? undefined : '3 5'} />)}
          <svg viewBox="0 0 100 100" preserveAspectRatio="none" overflow="visible">
            <path d={path + ' L' + x(last) + ' 100 L0 100 Z'} fill={'url(#' + gradient + ')'} />
            <path d={path} fill="none" stroke="currentColor" strokeWidth="2.5" vectorEffect="non-scaling-stroke" />
          </svg>
          {active !== null && <line x1={x(index) + '%'} x2={x(index) + '%'} y2="100%" stroke="currentColor" opacity=".4" />}
          {y.map((v, i) => <circle key={i} cx={x(i) + '%'} cy={v + '%'} r={active === i ? 5 : 2.5}
            fill={active === i ? 'currentColor' : 'var(--bg-surface)'} stroke="currentColor" strokeWidth="1.5" />)}
        </svg>
        <div className={styles.ticks}>{hours.map((label, i) =>
          <span key={label} style={{ left: x(i) + '%' }}>{label}</span>)}</div>
        {active !== null && <HourDetails tokens={tokens} index={index} below={y[index] < 50} />}
      </div>
    </div>
  </div>

  function point(event: React.PointerEvent<HTMLDivElement>) {
    const rect = event.currentTarget.getBoundingClientRect()
    const nearest = Math.round((event.clientX - rect.left) / rect.width * 23)
    setActive(nearest >= 0 && nearest <= last ? nearest : null)
  }
}

export function RuntimeTokens({ tokens }: { tokens: Tokens }) {
  const metrics = [
    [tr('发送'), number(tokens.sent_tokens)], [tr('接收'), number(tokens.received_tokens)],
    [tr('缓存 Token'), number(tokens.cached_tokens)],
  ]
  return <div className={styles.stack}>
    <section className={'card card-pad token-summary ' + styles.summary}>
      <div className={styles.total}>
        <div>{tokens.date} · {tokens.timezone}</div>
        <strong title={tr('合计')}>{number(tokens.total_tokens)} <small>Tokens</small></strong>
        <div>{tr('请求')} {number(tokens.request_count)}
          {tokens.estimated && <span className="badge badge-warning">{tr('含估算值')}</span>}
        </div>
      </div>
      <dl className={styles.metrics}>{metrics.map(([label, value]) => <div key={label}>
        <dt>{label}</dt><dd>{value}</dd>
      </div>)}</dl>
      <div className={styles.dial}>
        <UsageArc percent={tokens.cache_rate} />
        <strong>{tokens.cache_rate.toFixed(1)}%</strong>
        <span>{tr('缓存命中')}</span>
      </div>
    </section>
    <section className="card card-pad"><Trend tokens={tokens} /></section>
    <section className="card">
      <div className="card-head"><div className="section-title">{tr('按小时明细')}</div></div>
      <div className="table-wrap"><table className="table">
        <thead><tr><th>{tr('小时')}</th><th className="num">{tr('Token 合计')}</th></tr></thead>
        <tbody>{tokens.trend.map((n, i) => <tr key={i}><td className="mono">{time(i)}</td><td className="num">{number(n)}</td></tr>)}</tbody>
      </table></div>
    </section>
  </div>
}
