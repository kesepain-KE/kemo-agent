import { useLayoutEffect, useRef, type RefObject } from 'react'
import type { ChatItem } from '../types/api'

const step = 52
const maxDelay = 260

// 按本次可见流的卡片身份入场，不按正文版本。历史、续接快照、工具回执都不重播。
export function useOutputMotion(
  scroll: RefObject<HTMLElement | null>, live: ChatItem[], baseline: ChatItem[], skip: boolean,
) {
  const state = useRef({ baseline, seen: new Set<string>(), next: 0 })
  useLayoutEffect(() => {
    if (state.current.baseline !== baseline || !live.length) {
      state.current = { baseline, seen: new Set(), next: 0 }
    }
    if (!live.length) return
    const batch = state.current
    if (!batch.seen.size) for (const item of baseline) batch.seen.add(item.id)
    const fresh = new Set<string>()
    for (const item of live) {
      if (batch.seen.has(item.id)) continue
      if (item.kind !== 'tool' && item.kind !== 'reasoning' && !(item.kind === 'message' && item.role === 'assistant')) continue
      if (item.kind !== 'tool' && !item.content.trim()) continue
      batch.seen.add(item.id)
      fresh.add(item.id)
    }
    if (!fresh.size || skip || !scroll.current || !window.matchMedia?.('(prefers-reduced-motion: no-preference)').matches) return
    const now = performance.now()
    for (const card of scroll.current.querySelectorAll<HTMLElement>('[data-output-id]')) {
      if (!fresh.has(card.dataset.outputId!) || !card.animate || card.closest('[hidden]')) continue
      // performance.now() may be fractional. Keep the public animation timing
      // in whole milliseconds without changing the underlying schedule.
      const delay = Math.round(Math.min(maxDelay, Math.max(0, batch.next - now)))
      batch.next = now + delay + step
      card.animate([
        { opacity: 0, transform: 'translateX(-26px) scaleX(.94)', transformOrigin: 'left center' },
        { opacity: 1, transform: 'translateX(0) scaleX(1)', transformOrigin: 'left center' },
      ], { duration: 380, delay, easing: 'cubic-bezier(.18,.83,.22,1)', fill: 'backwards' })
      if (card.classList.contains('tool-call')) {
        card.querySelectorAll<HTMLElement>('.tool-call-head > :is(.tool-call-copy, .tool-call-summary, .tool-call-meta)')
          .forEach((part, i) => part.animate([
            { opacity: 0, translate: '-12px' }, { opacity: 1, translate: '0' },
          ], { duration: 235, delay: delay + 80 + i * 35, easing: 'ease-out', fill: 'backwards' }))
      }
    }
  }, [scroll, live, baseline, skip])
}
