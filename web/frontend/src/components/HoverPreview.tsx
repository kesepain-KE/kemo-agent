import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import styles from './HoverPreview.module.css'

interface HoverPreviewProps {
  children: ReactNode
  preview: ReactNode
  className?: string
  ariaLabel?: string
  as?: 'div' | 'p' | 'summary'
  overflowSelector?: string
}

export function HoverPreview({
  children, preview, className = '', ariaLabel, as: Host = 'div', overflowSelector,
}: HoverPreviewProps) {
  const previewRef = useRef<HTMLDivElement>(null)
  const openTimerRef = useRef<number | null>(null)
  const closeTimerRef = useRef<number | null>(null)
  const [position, setPosition] = useState<{ left: number; top: number; width: number; above: boolean } | null>(null)

  const cancelTimers = useCallback(() => {
    if (openTimerRef.current !== null) window.clearTimeout(openTimerRef.current)
    if (closeTimerRef.current !== null) window.clearTimeout(closeTimerRef.current)
    openTimerRef.current = null
    closeTimerRef.current = null
  }, [])
  const closeNow = useCallback(() => {
    cancelTimers()
    setPosition(null)
  }, [cancelTimers])
  const close = () => {
    if (openTimerRef.current !== null) window.clearTimeout(openTimerRef.current)
    if (closeTimerRef.current !== null) window.clearTimeout(closeTimerRef.current)
    openTimerRef.current = null
    closeTimerRef.current = window.setTimeout(() => {
      closeTimerRef.current = null
      setPosition(null)
    }, 80)
  }
  const open = (host: HTMLElement) => {
    cancelTimers()
    if (position) return
    openTimerRef.current = window.setTimeout(() => {
      openTimerRef.current = null
      const content = overflowSelector ? host.querySelector<HTMLElement>(overflowSelector) : host
      if (!content || (content.scrollHeight <= content.clientHeight + 1
        && content.scrollWidth <= content.clientWidth)) return
      const rect = host.getBoundingClientRect()
      const width = Math.min(Math.max(rect.width, 288), Math.max(288, window.innerWidth - 24))
      const left = Math.max(12, Math.min(rect.left, window.innerWidth - width - 12))
      const above = rect.bottom + 340 > window.innerHeight && rect.top > 340
      setPosition({
        left,
        top: above ? rect.top - 8 : rect.bottom + 8,
        width,
        above,
      })
    }, 200)
  }

  useEffect(() => {
    if (!position) return
    const dismiss = () => closeNow()
    const dismissScroll = (event: Event) => {
      if (previewRef.current?.contains(event.target as Node)) return
      closeNow()
    }
    window.addEventListener('resize', dismiss)
    window.addEventListener('scroll', dismissScroll, true)
    return () => {
      window.removeEventListener('resize', dismiss)
      window.removeEventListener('scroll', dismissScroll, true)
    }
  }, [position, closeNow])

  useEffect(() => () => {
    cancelTimers()
  }, [cancelTimers])

  return <>
    <Host
      className={className}
      tabIndex={0}
      aria-label={ariaLabel}
      onPointerEnter={event => open(event.currentTarget)}
      onPointerLeave={close}
      onFocus={event => open(event.currentTarget)}
      onBlur={close}
    >{children}</Host>
    {position ? createPortal(
      <div
        ref={previewRef}
        role="tooltip"
        className={`${styles.preview} ${position.above ? styles.above : ''}`}
        style={{ left: position.left, top: position.top, width: position.width }}
        onPointerEnter={cancelTimers}
        onPointerLeave={close}
      >{preview}</div>,
      document.body,
    ) : null}
  </>
}
