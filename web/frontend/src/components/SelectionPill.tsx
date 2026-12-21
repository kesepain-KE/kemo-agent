import { useLayoutEffect, useRef } from 'react'

// 在同一坐标系内移动一块底色；布局变化只校准落点，不重播选择动画。
export function SelectionPill({ value }: { value: string }) {
  const ref = useRef<HTMLSpanElement>(null)
  useLayoutEffect(() => {
    const pill = ref.current!
    const host = pill.parentElement!
    const target = host.querySelector<HTMLElement>('.nav-item.is-active, .tier-item[aria-pressed=true], .tab.is-active')
    if (!target) { pill.hidden = true; return }
    const before = pill.hidden || !pill.style.width ? null : pill.getBoundingClientRect()
    pill.hidden = false
    const place = () => {
      let left = 0, top = 0
      for (let el: HTMLElement | null = target; el && el !== host; el = el.offsetParent as HTMLElement | null) {
        left += el.offsetLeft
        top += el.offsetTop
      }
      Object.assign(pill.style, {
        left: left + 'px', top: top + 'px', width: target.offsetWidth + 'px', height: target.offsetHeight + 'px',
      })
    }
    pill.getAnimations?.().forEach(animation => animation.cancel())
    place()
    if (before?.width && pill.animate && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      const after = pill.getBoundingClientRect()
      const dx = before.left - after.left + (before.width - after.width) / 2
      const dy = before.top - after.top + (before.height - after.height) / 2
      if (after.width && after.height && Math.hypot(dx, dy) > 1) {
        const vertical = Math.abs(dy) > Math.abs(dx)
        const stretch = 1 + Math.min(.65, Math.hypot(dx, dy) / 300)
        pill.animate([
          { transform: `translate(${dx}px, ${dy}px) scale(${before.width / after.width}, ${before.height / after.height})` },
          { transform: `translate(${dx * .42}px, ${dy * .42}px) scale(${vertical ? .97 : stretch}, ${vertical ? stretch : .97})`, offset: .42 },
          { transform: 'scale(1)' },
        ], { duration: 365, easing: 'cubic-bezier(.25,.85,.42,1.15)' })
      }
    }
    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(place) : null
    observer?.observe(host)
    host.querySelectorAll(':scope > :not(.selection-pill)').forEach(item => observer?.observe(item))
    observer?.observe(target)
    window.addEventListener('resize', place)
    return () => { observer?.disconnect(); window.removeEventListener('resize', place) }
  }, [value])
  return <span ref={ref} className="selection-pill" aria-hidden="true" />
}
