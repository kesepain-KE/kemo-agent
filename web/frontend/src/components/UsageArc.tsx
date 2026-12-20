import { useId } from 'react'
import styles from './UsageArc.module.css'

const arc = 'M20.3 79.7 A42 42 0 1 1 79.7 79.7'

// 数字由调用处显示，弧线只做比例提示，不替代读数。
export function UsageArc({ percent }: { percent: number }) {
  const gradient = useId()
  if (!Number.isFinite(percent)) return null
  const value = Math.max(0, Math.min(100, percent))
  return <svg className={styles.arc} viewBox="0 0 100 90" aria-hidden="true" fill="none"
    strokeWidth="10" strokeLinecap="round">
    <defs>
      <linearGradient id={gradient}>
        <stop stopColor="var(--meter-start)" />
        <stop offset="1" stopColor="var(--meter-end)" />
      </linearGradient>
    </defs>
    <path d={arc} stroke="var(--bg-active)" />
    {value > 0 && <path className={styles.fill} d={arc} pathLength="100" stroke={`url(#${gradient})`}
      strokeDasharray="100" strokeDashoffset={100 - value} />}
  </svg>
}
