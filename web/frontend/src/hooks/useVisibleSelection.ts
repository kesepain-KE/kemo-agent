import { useLayoutEffect, useRef } from 'react'

/** Reveal a selected tab without scrolling the surrounding page or moving focus. */
export function useVisibleSelection<T extends HTMLElement>(key: string) {
  const ref = useRef<T>(null)
  useLayoutEffect(() => {
    const row = ref.current
    const active = row?.querySelector<HTMLElement>('[aria-current="page"], [aria-pressed="true"]')
    if (!row || !active) return
    const reveal = () => {
      if (row.scrollWidth <= row.clientWidth) return
      const bounds = row.getBoundingClientRect()
      const target = active.getBoundingClientRect()
      if (target.left < bounds.left || target.right > bounds.right) {
        row.scrollLeft += target.left - bounds.left - (bounds.width - target.width) / 2
      }
    }
    reveal()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(reveal)
    observer.observe(row)
    observer.observe(active)
    return () => observer.disconnect()
  }, [key])
  return ref
}
