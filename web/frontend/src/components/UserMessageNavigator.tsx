import { t as tr, useLanguage } from '../i18n'
import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type CSSProperties,
  type KeyboardEvent,
  type RefObject,
} from 'react'
import { SlideContent } from './SideDrawer'
import styles from './UserMessageNavigator.module.css'

export interface UserMessageMarker {
  id: string
  content: string
  integration_number: number
}

interface UserMessageNavigatorProps {
  markers: UserMessageMarker[]
  scrollContainerRef: RefObject<HTMLElement | null>
  integrationCount?: number
  navigating?: boolean
  onNavigate: (marker: UserMessageMarker) => void
}

type RoundProgressStyle = CSSProperties & {
  '--round-progress': string
}

const PAGE_SIZE = 60
// 指针离开后留一点余量，避免跨越相邻元素时反复开关。
const CLOSE_DELAY_MS = 140

export function compactUserMessagePreview(content: string, limit = 96) {
  const compact = content
    .replace(/```(?:[^\n]*)\n?([\s\S]*?)```/g, '$1')
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/<[^>]+>/g, ' ')
    .replace(/(^|\s)[#>*_~`-]+(?=\s)/g, '$1')
    .replace(/[*_~`]+/g, '')
    .replace(/\s+/g, ' ')
    .trim()
  if (!compact) return '空消息'
  return compact.length > limit ? `${compact.slice(0, limit).trimEnd()}…` : compact
}

function markerElements(container: HTMLElement) {
  return Array.from(container.querySelectorAll<HTMLElement>('[data-user-message-id]'))
}

function clamp(value: number, minimum: number, maximum: number) {
  return Math.min(Math.max(value, minimum), maximum)
}

export function UserMessageNavigator({
  markers,
  scrollContainerRef,
  integrationCount = 0,
  navigating = false,
  onNavigate,
}: UserMessageNavigatorProps) {
  useLanguage()
  const markerKey = markers.map((marker) => marker.id).join('\u0001')
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [offset, setOffset] = useState<number | null>(null)
  const [stride, setStride] = useState(52)
  const [activeId, setActiveId] = useState('')
  const panelRef = useRef<HTMLDivElement | null>(null)
  const surfaceRef = useRef<HTMLDivElement>(null)
  const listRef = useRef<HTMLDivElement | null>(null)
  const panelId = useId()
  const closeTimerRef = useRef<number | null>(null)
  const frameRef = useRef<number | null>(null)
  const markersRef = useRef(markers)
  markersRef.current = markers

  // 搜索范围是本对话的用户发言：标记本身只来自当前会话。
  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase()
    if (!needle) return markers
    return markers.filter((marker) => marker.content.toLowerCase().includes(needle))
  }, [markers, query])

  const totalRounds = Math.max(
    integrationCount,
    markers.reduce((count, marker) => Math.max(count, marker.integration_number), 0),
  )
  const active = markers.find((marker) => marker.id === activeId) ?? markers.at(-1)
  const currentId = active?.id
  const currentIndex = open ? filtered.findIndex((marker) => marker.id === currentId) : -1
  const start = clamp(offset ?? currentIndex - PAGE_SIZE / 2, 0, Math.max(0, filtered.length - PAGE_SIZE))
  const activeRound = active?.integration_number ?? totalRounds
  const roundProgress = totalRounds <= 1 ? 1 : clamp((activeRound - 1) / (totalRounds - 1), 0, 1)
  const progressStyle: RoundProgressStyle = { '--round-progress': `${roundProgress * 100}%` }

  const clearCloseTimer = useCallback(() => {
    if (closeTimerRef.current === null) return
    window.clearTimeout(closeTimerRef.current)
    closeTimerRef.current = null
  }, [])

  const close = useCallback(() => {
    clearCloseTimer()
    setOpen(false)
    setQuery('')
    setOffset(null)
  }, [clearCloseTimer])

  const openPanel = useCallback(() => {
    clearCloseTimer()
    setOpen(true)
  }, [clearCloseTimer])

  // 悬停即出现；触屏没有可靠的离开语义，交给点击与外部点击处理。
  const handlePointerEnter = useCallback((event: React.PointerEvent) => {
    if (event.pointerType === 'touch') return
    openPanel()
  }, [openPanel])

  const handlePointerLeave = useCallback((event: React.PointerEvent) => {
    if (event.pointerType === 'touch') return
    clearCloseTimer()
    closeTimerRef.current = window.setTimeout(() => {
      closeTimerRef.current = null
      setOpen(false)
      setQuery('')
      setOffset(null)
    }, CLOSE_DELAY_MS)
  }, [clearCloseTimer])

  const activate = useCallback((marker: UserMessageMarker) => {
    setActiveId(marker.id)
    onNavigate(marker)
    close()
  }, [close, onNavigate])

  const onSearchChange = useCallback((event: ChangeEvent<HTMLInputElement>) => {
    const value = event.target.value
    // 页数与回顶和搜索一起提交，避免先渲染「新结果 + 旧页数」。
    setQuery(value)
    setOffset(value ? 0 : null)
    if (listRef.current) listRef.current.scrollTop = 0
  }, [])

  useEffect(() => () => clearCloseTimer(), [clearCloseTimer])

  // 面板打开时，焦点可能仍在外面；Escape 需要在文档层兜住。
  useEffect(() => {
    if (!open) return
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if (event.key === 'Escape') close()
    }
    const closeOnOutside = (event: PointerEvent) => {
      if (panelRef.current?.contains(event.target as Node)) return
      close()
    }
    document.addEventListener('keydown', onKeyDown)
    document.addEventListener('pointerdown', closeOnOutside)
    return () => {
      document.removeEventListener('keydown', onKeyDown)
      document.removeEventListener('pointerdown', closeOnOutside)
    }
  }, [close, open])

  // 高亮跟随阅读位置：滚动时取最靠近视口中心的那条用户发言。
  useEffect(() => {
    const container = scrollContainerRef.current
    if (!container || markersRef.current.length === 0) return
    const knownIds = new Set(markersRef.current.map((marker) => marker.id))

    const updateActive = () => {
      const center = container.getBoundingClientRect().top + container.clientHeight / 2
      let closestId = ''
      let closestDistance = Number.POSITIVE_INFINITY
      for (const element of markerElements(container)) {
        const id = element.dataset.userMessageId || ''
        if (!knownIds.has(id)) continue
        const rect = element.getBoundingClientRect()
        const distance = Math.abs(rect.top + rect.height / 2 - center)
        if (distance < closestDistance) {
          closestDistance = distance
          closestId = id
        }
      }
      setActiveId((current) => (current === closestId ? current : closestId))
    }
    const schedule = () => {
      if (frameRef.current !== null) return
      const requestFrame = window.requestAnimationFrame
        ?? ((callback: FrameRequestCallback) => window.setTimeout(() => callback(Date.now()), 16))
      frameRef.current = requestFrame(() => {
        frameRef.current = null
        updateActive()
      })
    }

    schedule()
    container.addEventListener('scroll', schedule, { passive: true })
    window.addEventListener('resize', schedule)
    return () => {
      container.removeEventListener('scroll', schedule)
      window.removeEventListener('resize', schedule)
      if (frameRef.current !== null) {
        if (window.cancelAnimationFrame) window.cancelAnimationFrame(frameRef.current)
        else window.clearTimeout(frameRef.current)
      }
      frameRef.current = null
    }
  }, [markerKey, scrollContainerRef])

  useEffect(() => {
    if (!markers.some((marker) => marker.id === activeId)) setActiveId('')
  }, [activeId, markerKey, markers])

  useLayoutEffect(() => {
    if (!open) return
    const list = listRef.current
    const rows = list?.querySelectorAll('li')
    if (rows && rows.length > 1) {
      const height = rows[1].getBoundingClientRect().top - rows[0].getBoundingClientRect().top
      if (height > 0 && Math.abs(stride - height) > 0.1) setStride(height)
    }
    if (query) return
    const item = list?.querySelector<HTMLElement>('[aria-current="true"]')
    if (!list || !item) return
    const rect = item.getBoundingClientRect()
    const top = list.scrollTop + rect.top - list.getBoundingClientRect().top
    list.scrollTop = Math.max(0, top - (list.clientHeight - rect.height) / 2)
  }, [open, currentId, stride, query])

  // The preview is always one line. Preserve the native scrollbar extent while
  // keeping enough rows on both sides for wheel, touch and keyboard scrolling.
  const onListScroll = () => {
    const list = listRef.current
    if (!list || filtered.length <= PAGE_SIZE) return
    const top = Math.floor(list.scrollTop / stride)
    const bottom = Math.ceil((list.scrollTop + list.clientHeight) / stride)
    if (top < start + 10 || bottom > start + PAGE_SIZE - 10) {
      const next = clamp(top - 20, 0, filtered.length - PAGE_SIZE)
      if (next !== start) setOffset(next)
    }
  }

  const onPanelKeyDown = useCallback((event: KeyboardEvent<HTMLElement>) => {
    if (event.key !== 'Escape') return
    event.preventDefault()
    close()
  }, [close])

  if (markers.length === 0) return null

  const shown = open ? filtered.slice(start, start + PAGE_SIZE) : []

  return (
    <div
      ref={panelRef}
      className={`user-message-navigator ${styles.navigator}`}
      data-open={open}
      onKeyDown={onPanelKeyDown}
    >
      <button
        className={`user-message-hotspot ${styles.hotspot}`}
        type="button"
        aria-label={tr('用户消息历史')}
        aria-expanded={open}
        aria-controls={panelId}
        title={tr('用户消息历史')}
        onPointerEnter={handlePointerEnter}
        onPointerLeave={handlePointerLeave}
        onFocus={openPanel}
        onClick={openPanel}
      >
        <span
          className={`user-message-progress ${styles.progress}${navigating ? ` loading ${styles.loading}` : ''}`}
          role="progressbar"
          aria-label={tr('当前轮次位置')}
          aria-valuemin={1}
          aria-valuemax={Math.max(1, totalRounds)}
          aria-valuenow={Math.max(1, activeRound)}
          style={progressStyle}
        >
          <span className={`user-message-progress-thumb ${styles.thumb}`} />
        </span>
        <span className={styles.triggerLabel} aria-hidden="true">{activeRound}</span>
      </button>

      {navigating && !open ? <span className={styles.locating} aria-hidden="true">{tr('正在定位消息…')}</span> : null}

      <div
        ref={surfaceRef}
        inert={!open}
        aria-hidden={!open}
        id={panelId}
        className={`user-message-panel ${styles.panel}`}
        role="dialog"
        aria-label={tr('用户消息历史')}
        onPointerEnter={handlePointerEnter}
        onPointerLeave={handlePointerLeave}
      >
        <SlideContent open={open} panel={surfaceRef}>
          {open && <>
          <div className={styles.searchRow}>
            <input
              className={`user-message-search ${styles.search}`}
              type="search"
              value={query}
              onChange={onSearchChange}
              placeholder={tr('搜索本对话的用户消息')}
              aria-label={tr('搜索本对话的用户消息')}
            />
            <svg className={styles.searchIcon} viewBox="0 0 24 24" aria-hidden="true">
              <circle cx="11" cy="11" r="7" fill="none" stroke="currentColor" strokeWidth="2" />
              <path d="M16.5 16.5 21 21" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
            </svg>
          </div>

          <div className={styles.summary}>
            <span className={styles.summaryCount}>
              {query.trim() ? tr('匹配 {count} 条', { count: filtered.length }) : tr('{count} 轮对话', { count: totalRounds })}
            </span>
            <span className={styles.summaryHint}>{navigating ? tr('正在定位消息…') : tr('仅本对话的用户消息')}</span>
          </div>

          <div
            ref={listRef}
            className={`user-message-list ${styles.list}`}
            onScroll={onListScroll}
          >
            {shown.length === 0 ? (
              <p className={styles.empty}>{tr('没有匹配的用户消息')}</p>
            ) : (
              <ul className={styles.listItems} role="list" style={{
                paddingTop: start * stride, paddingBottom: (filtered.length - start - shown.length) * stride,
              }}>
                {shown.map((marker, index) => {
                  const current = marker.id === currentId
                  return (
                    <li key={marker.id} className={styles.listItem} role="listitem" aria-posinset={start + index + 1} aria-setsize={filtered.length}>
                      <button
                        className={`user-message-item ${styles.item}${current ? ` active ${styles.itemActive}` : ''}`}
                        type="button"
                        aria-current={current ? 'true' : undefined}
                        title={marker.content}
                        onClick={() => activate(marker)}
                      >
                        <span className={styles.itemRound}>{tr('第 {round} 轮', { round: marker.integration_number })}</span>
                        <span className={`user-message-item-text ${styles.itemText}`}>
                          {compactUserMessagePreview(marker.content, 120)}
                        </span>
                      </button>
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
          </>}
        </SlideContent>
      </div>

      <span className={`user-message-progress-status ${styles.status}`} role="status" aria-live="polite">
        {navigating ? tr('正在定位消息。') : ''}{tr('当前第 {round} 轮，共 {total} 轮', { round: Math.max(1, activeRound), total: Math.max(1, totalRounds) })}
      </span>
    </div>
  )
}
