import { useCallback, useLayoutEffect, useRef } from 'react'
import { isNearScrollBottom } from './chatState'

// A scrollable tool result can consume the wheel while the conversation is already at its edge.
export function innerScrollConsumesWheel(target: EventTarget, root: HTMLElement, delta: number) {
  for (let el = target instanceof Element ? target : null; el && el !== root; el = el.parentElement) {
    if (el.scrollHeight <= el.clientHeight) continue
    const style = getComputedStyle(el)
    if (!['auto', 'scroll', 'overlay'].includes(style.overflowY)) continue
    if (['contain', 'none'].includes(style.overscrollBehaviorY)) return true
    if (delta < 0 ? el.scrollTop > 0 : el.scrollTop + el.clientHeight < el.scrollHeight - 1) return true
  }
  return false
}

// Only a reader gesture may arm the timer. Restoring a scroll anchor is not a gesture.
export function useBottomFollow(scope: string, enabled: boolean, following: boolean, resume?: (value: boolean) => void) {
  const latest = useRef(resume)
  const gestureUntil = useRef(0)
  const pending = useRef<(() => void) | null>(null)
  const cancel = useCallback(() => {
    gestureUntil.current = 0
    pending.current?.()
    pending.current = null
  }, [])
  useLayoutEffect(() => { latest.current = resume }, [resume])
  useLayoutEffect(() => cancel, [scope, enabled, cancel])
  useLayoutEffect(() => { if (following) cancel() }, [following, cancel])

  const check = (el: HTMLElement) => {
    if (!pending.current && performance.now() >= gestureUntil.current) return
    const atEnd = () => el.isConnected && el.clientHeight > 0 && isNearScrollBottom(el, 1)
    if (!enabled || !atEnd()) {
      if (pending.current) cancel()
      return
    }
    if (pending.current) return
    const timer = window.setTimeout(() => {
      cancel()
      if (atEnd()) latest.current?.(true)
    }, 2000)
    // Streaming text and images can move the bottom without a scroll event.
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(() => {
      if (!atEnd()) cancel()
    })
    observer?.observe(el)
    const stream = el.querySelector('.chat-stream')
    if (stream) observer?.observe(stream)
    pending.current = () => { clearTimeout(timer); observer?.disconnect() }
  }
  // Keep inertial scrolling eligible, but never arm from a later layout change.
  const gesture = () => { if (enabled) gestureUntil.current = performance.now() + 1200 }
  return { cancel, gesture, check }
}
