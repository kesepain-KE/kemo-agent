import { useId, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { t } from '../i18n'
import { useSpatialPanel } from '../hooks/useSpatialPanel'
import type { RuntimeStatusResponse } from '../types/api'
import { UsageExplorer } from '../reference/UsageExplorer'
import { RuntimeTokens, type LineId } from '../reference/RuntimeTokens'
import { ReferenceIcon } from './KemoIcon'
import { CountUp } from './MetricMotion'
import { UsageArc } from './UsageArc'
import type { ScheduledTaskItem } from './RecentActivityCard'
import { statusLabel } from './ModuleUi'

export function RecentFan({ tasks, onHub, onSchedule }: {
  tasks: ScheduledTaskItem[]; onHub: () => void; onSchedule: () => void
}) {
  const [unfolded, setUnfolded] = useState(false)
  const id = useId()
  const cards = tasks.slice(0, 3)
  const folded = cards.length > 1 && !unfolded
  return <div className="welcome-section">
    <div className="welcome-section-head">
      <div className="welcome-section-title"><ReferenceIcon name="clock" small />{t('近期活动')}
        {cards.length > 1 && <button className="fan-toggle" aria-controls={id} aria-expanded={!folded}
          aria-label={t(folded ? '展开近期活动' : '收起近期活动')} onClick={() => setUnfolded(folded)}>
          {cards.length}<ReferenceIcon name="chevronDown" small />
        </button>}
      </div>
      <button className="btn btn-ghost btn-sm" onClick={onHub}>{t('任务中枢')}</button>
    </div>
    <div id={id} className="reference-recent-list" data-folded={folded}>
      {cards.map((task, i) => <button className="recent-task" key={task.id}
        inert={folded && i > 0} aria-hidden={folded && i > 0}
        aria-expanded={i === 0 && folded ? false : undefined}
        onClick={() => folded ? setUnfolded(true) : onSchedule()}>
        <div className="entry-icon"><ReferenceIcon name="clock" small /></div>
        <div className="reference-entry-copy"><div className="rt-title truncate">{task.title}</div>
          <div className="rt-sub">{task.schedule} · {task.nextRun}</div></div>
        <span className="badge">{statusLabel(task.status)}</span>
      </button>)}
      {!cards.length && <div className="empty"><div className="empty-title">{t('暂无待执行的定时任务')}</div></div>}
    </div>
  </div>
}

type Tokens = RuntimeStatusResponse['tokens']
const metrics = [
  ['total', '总 Token', '今日累计', 'total_tokens'],
  ['cached_tokens', 'Token 命中率', '缓存命中', 'cache_rate'],
  ['received_tokens', '输出 Token', '今日输出', 'received_tokens'],
] as const
const fmt = new Intl.NumberFormat('en-US')

function readout(tokens: Tokens | undefined, field: typeof metrics[number][3]) {
  const value = tokens?.[field]
  if (value == null || !Number.isFinite(value)) return '—'
  if (field === 'cache_rate' && tokens?.cache_base === 0) return '—'
  if (field === 'cache_rate') return <span className="welcome-cache-gauge">
    <UsageArc percent={value} /><span>{Math.max(0, value).toFixed(1)}%</span>
  </span>
  return <CountUp value={value} label={fmt.format(Math.max(0, Math.round(value)))} />
}

export function WelcomeMetrics({ tokens, user }: { tokens?: Tokens; user?: string }) {
  const [metric, setMetric] = useState<LineId>()
  const origin = useRef<HTMLButtonElement>(null)
  const open = Boolean(metric && tokens)
  const { layer, visible } = useSpatialPanel<HTMLDialogElement>(open, origin)
  useLayoutEffect(() => {
    if (visible || !origin.current) return
    origin.current.focus({ preventScroll: true })
    origin.current = null
  }, [visible])
  const close = () => setMetric(undefined)
  return <div className="welcome-metrics-panel" aria-label={t('Token 统计')}>
    {metrics.map(([id, label, caption, field]) =>
      <button type="button" className="welcome-metric" key={id} disabled={!tokens} aria-haspopup="dialog"
        onClick={event => { origin.current = event.currentTarget; setMetric(id) }}>
        <span className="welcome-metric-label">{t(label)}</span>
        <strong>{readout(tokens, field)}</strong><small>{t(caption)}</small>
      </button>)}
    {tokens && visible && createPortal(<dialog className="spatial-layer metric-layer" ref={layer}
      aria-label={t('Token 统计')} aria-hidden={!open} inert={!open}
      onCancel={event => { event.preventDefault(); close() }}
      onClick={event => { if (event.currentTarget === event.target) close() }}>
      <div className="metric-detail">
        <header><strong>{t('Token 消耗')}</strong>
          <button type="button" className="icon-btn" aria-label={t('关闭')} onClick={close}><ReferenceIcon name="close" /></button>
        </header>
        {user ? <UsageExplorer user={user} tokens={tokens} initial={metric} summaryOnly />
          : <RuntimeTokens tokens={tokens} initial={metric} />}
      </div>
    </dialog>, document.body)}
  </div>
}
