import { useLayoutEffect, useState, type CSSProperties, type RefObject } from 'react'

export function useAnchoredPopover(
  open: boolean,
  anchorRef: RefObject<HTMLElement | null>,
  { minWidth, maxHeight, preferAbove = false, align = 'end' }: {
    minWidth: number
    maxHeight: number
    preferAbove?: boolean
    align?: 'start' | 'end' | 'outside-right'
  },
  panelRef?: RefObject<HTMLElement | null>,
): CSSProperties {
  const [position, setPosition] = useState<CSSProperties>({
    position: 'fixed', left: 12, top: 12, bottom: 'auto', right: 'auto', width: minWidth, maxHeight,
  })

  useLayoutEffect(() => {
    if (!open) return
    let unfilteredHeight = 0
    const update = () => {
      const rect = anchorRef.current?.getBoundingClientRect()
      if (!rect) return
      const width = Math.min(Math.max(rect.width, minWidth), window.innerWidth - 24)
      const anchorTop = Math.max(12, Math.min(rect.top, window.innerHeight - 12))
      const anchorBottom = Math.max(12, Math.min(rect.bottom, window.innerHeight - 12))
      // 用布局高度而非带缩放动画的外接矩形；受限时补回内层列表被折叠的部分。
      const panel = panelRef?.current
      const list = panel?.querySelector<HTMLElement>('[data-choice-scroll]')
      const overflow = list ? list.scrollHeight - list.clientHeight : 0
      const measured = panel?.offsetHeight
        ? Math.min(maxHeight, Math.max(panel.offsetHeight, panel.scrollHeight) + overflow)
        : maxHeight
      // 搜索结果变少时不跨过触发器跳到另一侧，视口变化仍可重新选边。
      if (!panel?.hasAttribute('data-filtered')) unfilteredHeight = measured
      const needed = Math.max(measured, unfilteredHeight)
      if (align === 'outside-right') {
        const left = (anchorRef.current?.closest('aside')?.getBoundingClientRect().right ?? rect.right) + 8
        if (left + width <= window.innerWidth - 12) {
          const height = Math.min(maxHeight, window.innerHeight - 24)
          setPosition({
            position: 'fixed', left, width, maxHeight: height, bottom: 'auto', right: 'auto',
            top: Math.max(12, Math.min(anchorTop, window.innerHeight - Math.min(needed, height) - 12)),
          })
          return
        }
      }
      const above = Math.max(0, anchorTop - 20)
      const below = Math.max(0, window.innerHeight - anchorBottom - 20)
      const upward = preferAbove ? above >= needed || above >= below : below < needed && above > below
      setPosition({
        position: 'fixed',
        left: Math.max(12, Math.min(align === 'start' ? rect.left : rect.right - width, window.innerWidth - width - 12)),
        right: 'auto',
        // Reset the opposite edge explicitly: removing an inline value can restore a CSS offset.
        top: upward ? 'auto' : anchorBottom + 8,
        bottom: upward ? window.innerHeight - anchorTop + 8 : 'auto',
        width,
        maxHeight: Math.min(maxHeight, upward ? above : below),
      })
    }
    update()
    const observer = typeof ResizeObserver === 'undefined' ? undefined : new ResizeObserver(update)
    if (panelRef?.current) observer?.observe(panelRef.current)
    if (anchorRef.current) {
      observer?.observe(anchorRef.current)
      const container = anchorRef.current.closest('.composer-inner, .reference-model-menu')
      if (container) observer?.observe(container)
    }
    window.addEventListener('resize', update)
    window.addEventListener('scroll', update, true)
    return () => {
      observer?.disconnect()
      window.removeEventListener('resize', update)
      window.removeEventListener('scroll', update, true)
    }
  }, [open, anchorRef, panelRef, minWidth, maxHeight, preferAbove, align])

  return position
}
