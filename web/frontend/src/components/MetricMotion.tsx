import { useLayoutEffect, useRef } from 'react'

// 真值始终参与布局和朗读。只有首次展示滚数，后续轮询直接更新。
export function CountUp({ value, label }: { value: number; label?: string }) {
  const ref = useRef<HTMLSpanElement>(null)
  const started = useRef(false)
  useLayoutEffect(() => {
    const node = ref.current
    if (!node || started.current || !Number.isFinite(value) || value <= 0 ||
      !window.matchMedia?.('(prefers-reduced-motion: no-preference)').matches) return
    const begin = performance.now() + 80
    const fmt = new Intl.NumberFormat(document.documentElement.lang || 'en-US')
    let frame = 0
    const tick = (now: number) => {
      started.current = true
      const t = Math.max(0, (now - begin) / 480)
      if (t >= 1) { delete node.dataset.counting; return }
      node.dataset.counting = fmt.format(Math.round(value * (1 - (1 - t) ** 3)))
      frame = requestAnimationFrame(tick)
    }
    node.dataset.counting = '0'
    frame = requestAnimationFrame(tick)
    return () => { cancelAnimationFrame(frame); delete node.dataset.counting }
  }, [value])
  return <span ref={ref} className="count-up">{label ?? value}</span>
}

export function RatioMark({ count, total }: { count: number; total: number }) {
  const ratio = total > 0 ? Math.min(1, Math.max(0, count / total)) : 0
  return <svg className="ratio-mark" width="20" height="20" viewBox="0 0 24 24" fill="none"
    aria-hidden="true" stroke="currentColor" strokeWidth="3">
    <circle cx="12" cy="12" r="9" opacity=".16" />
    <circle cx="12" cy="12" r="9" transform="rotate(-90 12 12)" pathLength="1"
      strokeDasharray="1" strokeDashoffset={1 - ratio} strokeLinecap={ratio ? 'round' : 'butt'} />
  </svg>
}
