import { useCallback, useLayoutEffect, useRef, type RefObject } from 'react'
import { useQueryClient, type QueryClient } from '@tanstack/react-query'

type Anchor = { id: string; offset: number }
type Position = { top: number | null; anchor?: Anchor }
const positions = new WeakMap<QueryClient, Map<string, Position>>()

// Only measure on departure. A turn's initial card survives folding, replay and re-pagination.
function capture(el: HTMLElement): Position {
  const top = el.scrollTop
  const origin = el.getBoundingClientRect().top
  let anchor: Anchor | undefined
  for (const row of el.querySelectorAll<HTMLElement>('[data-user-message-id]')) {
    const rect = row.getBoundingClientRect()
    if (!rect.height) continue
    if (anchor && rect.top > origin) break
    anchor = { id: row.dataset.userMessageId!, offset: rect.top - origin }
  }
  return { top, anchor }
}

export function useChatReadingPosition(
  scope: string, ready: boolean, scroll: RefObject<HTMLDivElement | null>,
  lastTop: RefObject<number>, following: RefObject<boolean>,
  locate: (anchor: Anchor) => boolean,
) {
  const client = useQueryClient()
  const pending = useRef<Position | null>(null)
  const observer = useRef<ResizeObserver | null>(null)
  const release = useCallback(() => {
    pending.current = null
    observer.current?.disconnect()
    observer.current = null
  }, [])

  useLayoutEffect(() => {
    const el = scroll.current
    if (!scope || !el) return
    const cache = positions.get(client) ?? new Map<string, Position>()
    positions.set(client, cache)
    pending.current = cache.get(scope) ?? { top: null }
    return () => {
      // During a direct session switch React may already have replaced the old rows.
      const same = el.dataset.readingScope === scope
      if (!pending.current && (!same || el.querySelector('.chat-stream.show'))) {
        cache.delete(scope)
        cache.set(scope, same ? capture(el) : { top: lastTop.current })
        if (cache.size > 6) cache.delete(cache.keys().next().value!)
      }
      release()
    }
  }, [client, scope, scroll, lastTop, release])

  const alignPosition = useCallback((el: HTMLElement, row?: HTMLElement, offset = 0) => {
    release()
    const align = () => {
      if (row) {
        if (!row.isConnected) return release()
        el.scrollTop += row.getBoundingClientRect().top - el.getBoundingClientRect().top - offset
      } else el.scrollTop = el.scrollHeight
      lastTop.current = el.scrollTop
    }
    align()
    // Late Markdown, images or composer sizing can change the scroll extent after commit.
    const stream = el.querySelector('.chat-stream')
    if (stream && typeof ResizeObserver !== 'undefined') {
      observer.current = new ResizeObserver(align)
      observer.current.observe(el)
      observer.current.observe(stream)
    }
  }, [lastTop, release])

  useLayoutEffect(() => {
    const position = pending.current
    const el = scroll.current
    if (!position || !el || !ready) return
    pending.current = null
    if (following.current) return alignPosition(el)
    const anchor = position.anchor
    const row = anchor && Array.from(el.querySelectorAll<HTMLElement>('[data-user-message-id]'))
      .find(node => node.dataset.userMessageId === anchor.id)
    if (anchor && !row && locate(anchor)) return

    if (anchor && row) return alignPosition(el, row, anchor.offset)
    el.scrollTop = position.top ?? el.scrollHeight
    lastTop.current = el.scrollTop
  }, [scope, ready, scroll, lastTop, following, locate, alignPosition])

  return { releasePosition: release, alignPosition }
}
