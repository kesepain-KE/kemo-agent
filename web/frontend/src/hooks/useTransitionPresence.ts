import { useLayoutEffect, useRef, useState, type RefObject } from 'react'

// 只等待当前面板自己的过渡。立即重开时，取消旧的卸载回调，由 CSS 从当前位置反向过渡。
export function useTransitionPresence(open: boolean, panel: RefObject<HTMLElement | null>, property: 'transform' | 'opacity') {
  const [present, setPresent] = useState(open)
  useLayoutEffect(() => {
    if (open) { setPresent(true); return }
    if (!present) return
    const transition = panel.current?.getAnimations?.().find(animation =>
      'transitionProperty' in animation && animation.transitionProperty === property)
    if (!transition) { setPresent(false); return }
    let cancelled = false
    const release = () => { if (!cancelled) setPresent(false) }
    void transition.finished.then(release, release)
    return () => { cancelled = true }
  }, [open, panel, present, property])
  return open || present
}

type Origin = `${'top' | 'bottom'}-${'left' | 'center' | 'right'}`

export function usePopoverMotion<T extends HTMLElement = HTMLDivElement>(
  open: boolean, origin: Origin, panel?: RefObject<T | null>,
) {
  const local = useRef<T>(null)
  const ref = panel ?? local
  const present = useTransitionPresence(open, ref, 'opacity')
  return present ? { ref, 'data-popover': origin, inert: !open, 'aria-hidden': !open } : null
}
