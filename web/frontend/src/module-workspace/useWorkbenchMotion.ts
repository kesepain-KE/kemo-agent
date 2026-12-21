import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { panelMotion } from '../hooks/panelMotion'

export function useWorkbenchMotion() {
  const [expanded, setExpanded] = useState(false)
  const [fullscreen, setFullscreen] = useState(false)
  const panel = useRef<HTMLElement>(null)
  const workspace = useRef<HTMLDivElement>(null)
  const before = useRef<DOMRect | undefined>(undefined)
  const motion = useRef<Animation | undefined>(undefined)
  const capture = useCallback(() => {
    before.current = panel.current?.getBoundingClientRect()
    motion.current?.cancel()
  }, [])
  const resize = useCallback((next: boolean) => {
    if (expanded === next) return
    if (!fullscreen) capture()
    setExpanded(next)
  }, [capture, expanded, fullscreen])

  useLayoutEffect(() => {
    const el = panel.current
    const from = before.current
    before.current = undefined
    if (!el || !from) return
    const growing = el.offsetWidth * el.offsetHeight >= from.width * from.height
    const animation = panelMotion(el, from, growing)
    motion.current = animation
    if (!animation) return
    el.dataset.resizing = ''
    const release = () => { if (motion.current === animation) delete el.dataset.resizing }
    void animation.finished.then(release, release)
    return () => { animation.cancel(); delete el.dataset.resizing }
  }, [expanded, fullscreen])

  useLayoutEffect(() => {
    const changed = () => {
      const active = !!workspace.current && document.fullscreenElement === workspace.current
      if (fullscreen && !active && !before.current) {
        // Escape exits the top layer before fullscreenchange is delivered.
        before.current = new DOMRect(0, 0, window.innerWidth, window.innerHeight)
      }
      setFullscreen(active)
    }
    document.addEventListener('fullscreenchange', changed)
    return () => document.removeEventListener('fullscreenchange', changed)
  }, [fullscreen])

  return { panel, workspace, expanded, fullscreen, resize, capture }
}
