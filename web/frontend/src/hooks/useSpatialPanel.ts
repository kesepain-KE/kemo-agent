import { useLayoutEffect, useRef, type RefObject } from 'react'
import { useTransitionPresence } from './useTransitionPresence'

// 遮罩负责过渡寿命；内容只挂载一次，从原卡片的实际轮廓展开，收起时重新测量落点。
export function useSpatialPanel<T extends HTMLElement>(open: boolean, source: RefObject<HTMLElement | null>) {
  const layer = useRef<T>(null)
  const motion = useRef<Animation | null>(null)
  const visible = useTransitionPresence(open, layer, 'opacity')
  useLayoutEffect(() => {
    const host = layer.current
    if (!host) { motion.current = null; return }
    const anchor = source.current
    if (!anchor) return
    if (host instanceof HTMLDialogElement && open && !host.open) {
      if (host.showModal) host.showModal()
      else host.open = true
    }
    const panel = host.firstElementChild as HTMLElement | null
    if (!panel?.animate || window.matchMedia('(prefers-reduced-motion: reduce)').matches) return
    const from = anchor.getBoundingClientRect()
    const current = panel.getBoundingClientRect()
    const reversing = motion.current?.playState === 'running'
    motion.current?.cancel()
    const to = panel.getBoundingClientRect()
    if (!to.width || !to.height || !from.width || !from.height) return
    const fit = (box: DOMRect) => {
      const x = box.x - to.x + (box.width - to.width) / 2
      const y = box.y - to.y + (box.height - to.height) / 2
      return `translate(${x}px, ${y}px) scale(${box.width / to.width}, ${box.height / to.height})`
    }
    const origin = fit(from)
    motion.current = panel.animate([{ transform: open && !reversing ? origin : fit(current) }, { transform: open ? 'none' : origin }], {
      duration: open ? 390 : 275, easing: open ? 'cubic-bezier(.22,1,.36,1)' : 'cubic-bezier(.42,0,.35,1)',
      fill: open ? 'none' : 'forwards',
    })
  }, [open, source, visible])
  return { layer, visible }
}
