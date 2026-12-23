import { useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent, type PointerEvent } from 'react'
import { ChevronLeft, ChevronRight } from 'lucide-react'
import { t, useLanguage } from '../i18n'
import { SelectionPill } from './SelectionPill'
import styles from './HistoryCalendar.module.css'

export function shanghaiDateValue(now = new Date()): string {
  const parts = new Intl.DateTimeFormat('en', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(now)
  const values = Object.fromEntries(parts.map((part) => [part.type, part.value]))
  return `${values.year}-${values.month}-${values.day}`
}

export function archiveDateLabel(value: string): string {
  if (!value) return ''
  const [year, month, day] = value.split('-').map(Number)
  return t('{year}年{month}月{day}日', { year, month, day })
}

// 上海自然日已由调用方确定；只用 UTC 做日历加减，避免浏览器本地时区影响周界。
function dateAt(year: number, month: number, day: number) {
  return new Date(Date.UTC(year, month - 1, day)).toISOString().slice(0, 10)
}

function monthGrid(year: number, month: number) {
  const first = (new Date(Date.UTC(year, month - 1, 1)).getUTCDay() + 6) % 7
  return Array.from({ length: 42 }, (_, i) => dateAt(year, month, i - first + 1))
}

interface Props {
  today: string
  allowFuture?: boolean
  selected: string
  onChange: (date: string) => void
}

export function HistoryCalendar({ today, selected, onChange, allowFuture = false }: Props) {
  const language = useLanguage()
  const weekdays = useMemo(() => {
    const formatter = new Intl.DateTimeFormat(language, { weekday: language === 'zh-CN' ? 'narrow' : 'short' })
    return Array.from({ length: 7 }, (_, i) => formatter.format(new Date(2024, 0, 1 + i)))
  }, [language])
  const [weekly, setWeekly] = useState(false)
  const [cursor, setCursor] = useState(selected || today)
  const [year, month, day] = cursor.split('-').map(Number)
  const days = useMemo(() => monthGrid(year, month), [year, month])
  const anchor = days.indexOf(cursor)
  const row = Math.floor(anchor / 7)
  const grid = useRef<HTMLDivElement>(null)
  const pendingFocus = useRef(false)
  useLayoutEffect(() => {
    if (!pendingFocus.current) return
    pendingFocus.current = false
    grid.current?.querySelector<HTMLButtonElement>(`[data-date="${cursor}"]`)?.focus()
  }, [cursor])
  const reference = selected || today
  const previousSelection = useRef(reference)
  useLayoutEffect(() => {
    if (previousSelection.current === reference) return
    previousSelection.current = reference
    if (cursor !== reference) {
      pendingFocus.current = Boolean(grid.current?.contains(document.activeElement))
      setCursor(reference)
    }
  }, [cursor, reference])
  const navigate = (event: KeyboardEvent, index: number) => {
    const offset = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 }[event.key]
    if (!offset || event.altKey || event.metaKey || event.ctrlKey) return
    event.preventDefault()
    const next = dateAt(year, month, day + index - anchor + offset)
    if (!allowFuture && next > today) return
    if (next === cursor) grid.current?.querySelector<HTMLButtonElement>(`[data-date="${next}"]`)?.focus()
    else { pendingFocus.current = true; setCursor(next) }
  }
  const move = (step: number) => {
    if (weekly) {
      const next = dateAt(year, month, day + step * 7)
      setCursor(!allowFuture && next > today ? today : next)
      return
    }
    const last = new Date(Date.UTC(year, month + step, 0)).getUTCDate()
    const next = dateAt(year, month + step, Math.min(day, last))
    const preferred = selected || today
    const target = next.slice(0, 7) === preferred.slice(0, 7) ? preferred : next
    setCursor(!allowFuture && target > today ? today : target)
  }
  const choose = (value: string) => {
    if (!allowFuture && value > today) return
    setCursor(value || today)
    onChange(value)
  }

  // 拖动只改变折叠进度，越过阈值后才接管指针，普通点击仍交给日期按钮。
  const drag = useRef<{ id: number; start: number; progress: number } | null>(null)
  const scrub = (event: PointerEvent<HTMLDivElement>) => {
    const gesture = drag.current
    if (!gesture || event.pointerId !== gesture.id) return
    const panel = event.currentTarget
    if (panel.clientWidth <= 0) return
    const distance = gesture.start - event.clientY
    if (!panel.hasAttribute('data-dragging')) {
      if (Math.abs(distance) < 7) return
      panel.setPointerCapture(gesture.id)
      panel.dataset.dragging = 'true'
    }
    gesture.progress = Math.max(0, Math.min(1, Number(weekly) + distance / (panel.clientWidth * 5 / 7)))
    panel.style.setProperty('--history-fold', String(gesture.progress))
  }
  const finish = (event: PointerEvent<HTMLDivElement>) => {
    const gesture = drag.current
    if (!gesture || event.pointerId !== gesture.id) return
    drag.current = null
    const panel = event.currentTarget
    if (!panel.hasAttribute('data-dragging')) return
    if (event.type === 'pointerup') setWeekly(gesture.progress > (weekly ? .7 : .3))
    delete panel.dataset.dragging
    panel.style.removeProperty('--history-fold')
  }

  return <>
    <header data-choice-row className={styles.header}>
      <button type="button" onClick={() => move(-1)} aria-label={weekly ? t('上一周') : t('上一个月')}><ChevronLeft size={18} /></button>
      <strong aria-live="polite">{t('{year}年{month}月', { year, month })}</strong>
      <button type="button" onClick={() => move(1)} aria-label={weekly ? t('下一周') : t('下一个月')}><ChevronRight size={18} /></button>
      <div className={`pill-host pill-options ${styles.scope}`}>
        <SelectionPill value={weekly ? 'week' : 'month'} elastic />
        <button type="button" aria-pressed={weekly} onClick={() => setWeekly(true)}>{t('周')}</button>
        <button type="button" aria-pressed={!weekly} onClick={() => setWeekly(false)}>{t('月')}</button>
      </div>
    </header>
    <div data-choice-row className={styles.weekdays}>
      {weekdays.map((label, i) => <span key={i}>{label}</span>)}
    </div>
    <div data-choice-row className={styles.viewport} data-weekly={weekly} style={{ '--anchor-row': row } as CSSProperties}
      onPointerDown={event => {
        if (event.isPrimary && event.button === 0) {
          drag.current = { id: event.pointerId, start: event.clientY, progress: Number(weekly) }
        }
      }}
      onPointerMove={scrub} onPointerUp={finish} onPointerCancel={finish}
      onLostPointerCapture={event => { if (event.target === event.currentTarget) finish(event) }}>
      <div ref={grid} className={`pill-host pill-options ${styles.days}`}>
        <SelectionPill key={cursor.slice(0, 7)} value={selected} elastic />
        {days.map((value, i) => {
          const delta = Math.floor(i / 7) - row
          const hidden = weekly && delta !== 0
          const delay = Math.min(.41, Math.abs(delta) * .075 + Math.abs(i % 7 - anchor % 7) * .02)
          return <button key={value} type="button" data-date={value}
            style={{ '--row-offset': delta, '--delay': delay } as CSSProperties}
            data-anchor={delta === 0} data-outside={!weekly && Number(value.slice(5, 7)) !== month}
            aria-hidden={hidden} disabled={hidden || (!allowFuture && value > today)}
            aria-label={archiveDateLabel(value)} aria-pressed={value === selected}
            aria-current={value === today ? 'date' : undefined}
            tabIndex={value === cursor ? 0 : -1} onKeyDown={event => navigate(event, i)}
            onClick={() => choose(value)}>{Number(value.slice(-2))}</button>
        })}
      </div>
    </div>
    <footer data-choice-row className={styles.footer}>
      <button type="button" onClick={() => choose('')}>{t('清除')}</button>
      <button type="button" onClick={() => choose(today)}>{t('今天')}</button>
    </footer>
  </>
}
