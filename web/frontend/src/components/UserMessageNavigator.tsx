import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type CSSProperties,
  type KeyboardEvent,
  type RefObject,
} from 'react'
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
  onNavigate: (id: string) => void
}

type RoundProgressStyle = CSSProperties & {
  '--round-progress': string
}

const PAGE_SIZE = 60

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
  const markerIds = markers.map((marker) => marker.id).join('\u0001')
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [visibleCount, setVisibleCount] = useState(PAGE_SIZE)
  const [viewportActiveId, setViewportActiveId] = useState(markers.at(-1)?.id ?? '')
  const panelRef = useRef<HTMLDivElement | null>(null)
  const listRef = useRef<HTMLDivElement | null>(null)
  const searchRef = useRef<HTMLInputElement | null>(null)
  const panelId = useId()
  const frameRef = useRef<number | null>(null)
  const markersRef = useRef(markers)
  markersRef.current = markers

  // Only this conversation's user messages are searched: markers already
  // contain exactly the user turns of the active session.
  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase()
    if (!needle) return markers
    return markers.filter((marker) => marker.content.toLowerCase().includes(needle))
  }, [markers, query])

  const totalRounds = Math.max(
    integrationCount,
    markers.reduce((count, marker) => Math.max(count, marker.integration_number), 0),
  )

  const activeId = markers.some((marker) => marker.id === viewportActiveId)
    ? viewportActiveId
    : markers.at(-1)?.id ?? ''
  const activeRound = markers.find((marker) => marker.id === activeId)?.integration_number ?? totalRounds
  const roundProgress = totalRounds <= 1 ? 1 : clamp((activeRound - 1) / (totalRounds - 1), 0, 1)
  const progressStyle: RoundProgressStyle = { '--round-progress': `${roundProgress * 100}%` }

  const close = useCallback(() => {
    setOpen(false)
    setQuery('')
    setVisibleCount(PAGE_SIZE)
  }, [])

  const openPanel = useCallback(() => {
    setOpen((current) => (current ? current : true))
  }, [])

  const activate = useCallback((marker: UserMessageMarker) => {
    setViewportActiveId(marker.id)
    onNavigate(marker.id)
    setOpen(false)
    setQuery('')
    setVisibleCount(PAGE_SIZE)
  }, [onNavigate])

  // Reset paging whenever the filter changes so a new search starts at the top.
  useEffect(() => {
    setVisibleCount(PAGE_SIZE)
    if (listRef.current) listRef.current.scrollTop = 0
  }, [query])

  useEffect(() => {
    if (open) searchRef.current?.focus()
  }, [open])

  useEffect(() => {
    if (!open) return
    const closeOnOutside = (event: PointerEvent) => {
      if (panelRef.current?.contains(event.target as Node)) return
      close()
    }
    document.addEventListener('pointerdown', closeOnOutside)
    return () => document.removeEventListener('pointerdown', closeOnOutside)
  }, [close, open])

  useEffect(() => {
    const container = scrollContainerRef.current
    if (!container || markersRef.current.length === 0) return
    const knownIds = new Set(markersRef.current.map((marker) => marker.id))

    const updateActiveMarker = () => {
      const viewportCenter = container.getBoundingClientRect().top + container.clientHeight / 2
      let closestId = markersRef.current[0]?.id ?? ''
      let closestDistance = Number.POSITIVE_INFINITY
      for (const element of markerElements(container)) {
        const id = element.dataset.userMessageId || ''
        if (!knownIds.has(id)) continue
        const rect = element.getBoundingClientRect()
        const distance = Math.abs(rect.top + rect.height / 2 - viewportCenter)
        if (distance < closestDistance) {
          closestDistance = distance
          closestId = id
        }
      }
      setViewportActiveId((current) => (current === closestId ? current : closestId))
    }
    const scheduleUpdate = () => {
      if (frameRef.current !== null) return
      const requestFrame = window.requestAnimationFrame
        ?? ((callback: FrameRequestCallback) => window.setTimeout(() => callback(Date.now()), 16))
      frameRef.current = requestFrame(() => {
        frameRef.current = null
        updateActiveMarker()
      })
    }

    scheduleUpdate()
    container.addEventListener('scroll', scheduleUpdate, { passive: true })
    window.addEventListener('resize', scheduleUpdate)
    return () => {
      container.removeEventListener('scroll', scheduleUpdate)
      window.removeEventListener('resize', scheduleUpdate)
      if (frameRef.current !== null) {
        if (window.cancelAnimationFrame) window.cancelAnimationFrame(frameRef.current)
        else window.clearTimeout(frameRef.current)
      }
      frameRef.current = null
    }
  }, [markerIds, scrollContainerRef])

  useEffect(() => {
    const currentMarkers = markersRef.current
    if (!currentMarkers.some((marker) => marker.id === viewportActiveId)) {
      setViewportActiveId(currentMarkers.at(-1)?.id ?? '')
    }
  }, [markerIds, viewportActiveId])

  const onSearchChange = useCallback((event: ChangeEvent<HTMLInputElement>) => {
    setQuery(event.target.value)
  }, [])

  const onListScroll = useCallback(() => {
    const list = listRef.current
    if (!list) return
    if (list.scrollTop + list.clientHeight < list.scrollHeight - 48) return
    setVisibleCount((current) => (current >= filtered.length ? current : current + PAGE_SIZE))
  }, [filtered.length])

  const onPanelKeyDown = useCallback((event: KeyboardEvent<HTMLElement>) => {
    if (event.key === 'Escape') {
      event.preventDefault()
      close()
    }
  }, [close])

  if (markers.length === 0) return null

  const shown = filtered.slice(0, visibleCount)

  return (
    <div
      ref={panelRef}
      className={`user-message-navigator ${styles.navigator}`}
      data-open={open}
      onKeyDown={onPanelKeyDown}
    >
      <button
        className={`user-message-trigger ${styles.trigger}`}
        type="button"
        aria-expanded={open}
        aria-controls={panelId}
        aria-label={`用户消息历史：共 ${totalRounds} 轮`}
        title="用户消息历史"
        onClick={() => (open ? close() : openPanel())}
      >
        <span
          className={`user-message-progress ${styles.progress}${navigating ? ` loading ${styles.loading}` : ''}`}
          role="progressbar"
          aria-label="当前轮次位置"
          aria-valuemin={1}
          aria-valuemax={Math.max(1, totalRounds)}
          aria-valuenow={Math.max(1, activeRound)}
          style={progressStyle}
        >
          <span className={`user-message-progress-thumb ${styles.thumb}`} />
        </span>
        <span className={styles.triggerLabel} aria-hidden="true">{activeRound}</span>
      </button>

      {open ? (
        <div id={panelId} className={`user-message-panel ${styles.panel}`} role="dialog" aria-label="用户消息历史">
          <div className={styles.searchRow}>
            <input
              ref={searchRef}
              className={`user-message-search ${styles.search}`}
              type="search"
              value={query}
              onChange={onSearchChange}
              placeholder="搜索本对话的用户消息"
              aria-label="搜索本对话的用户消息"
            />
            <svg className={styles.searchIcon} viewBox="0 0 24 24" aria-hidden="true">
              <circle cx="11" cy="11" r="7" fill="none" stroke="currentColor" strokeWidth="2" />
              <path d="M16.5 16.5 21 21" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
            </svg>
          </div>

          <div className={styles.summary}>
            <span className={styles.summaryCount}>
              {query.trim() ? `匹配 ${filtered.length} 条` : `${totalRounds} 轮对话`}
            </span>
            <span className={styles.summaryHint}>仅本对话的用户消息</span>
          </div>

          <div
            ref={listRef}
            className={`user-message-list ${styles.list}`}
            role="list"
            onScroll={onListScroll}
          >
            {shown.length === 0 ? (
              <p className={styles.empty}>没有匹配的用户消息</p>
            ) : shown.map((marker) => {
              const current = marker.id === activeId
              return (
                <button
                  key={marker.id}
                  className={`user-message-item ${styles.item}${current ? ` active ${styles.itemActive}` : ''}`}
                  type="button"
                  role="listitem"
                  aria-current={current ? 'true' : undefined}
                  title={marker.content}
                  onClick={() => activate(marker)}
                >
                  <span className={styles.itemRound}>第 {marker.integration_number} 轮</span>
                  <span className={`user-message-item-text ${styles.itemText}`}>
                    {compactUserMessagePreview(marker.content, 120)}
                  </span>
                </button>
              )
            })}
            {visibleCount < filtered.length ? (
              <button
                className={`user-message-more ${styles.more}`}
                type="button"
                onClick={() => setVisibleCount((current) => current + PAGE_SIZE)}
              >
                继续显示（还有 {filtered.length - visibleCount} 条）
              </button>
            ) : null}
          </div>
        </div>
      ) : null}

      <span className={`user-message-progress-status ${styles.status}`} role="status" aria-live="polite">
        {navigating ? '正在定位消息。' : ''}当前第 {Math.max(1, activeRound)} 轮，共 {Math.max(1, totalRounds)} 轮
      </span>
    </div>
  )
}
