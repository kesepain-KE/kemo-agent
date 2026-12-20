import { memo, useEffect, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from 'react'

// 关闭时业务状态可以立即重置，滑出的内容仍保持关前的筛选、滚动位置和轮廓。
const Frame = memo(({ children }: { children: ReactNode; exiting: boolean }) => <>{children}</>,
  (_, next) => next.exiting)

export function SlideContent({ open, panel, children }: {
  open: boolean; panel: RefObject<HTMLElement | null>; children: ReactNode
}) {
  const [present, setPresent] = useState(open)
  useLayoutEffect(() => {
    if (open) { setPresent(true); return }
    if (!present) return
    const slide = panel.current?.getAnimations?.().find(animation =>
      'transitionProperty' in animation && animation.transitionProperty === 'transform')
    if (!slide) { setPresent(false); return }
    let cancelled = false
    const release = () => { if (!cancelled) setPresent(false) }
    void slide.finished.then(release, release)
    return () => { cancelled = true }
  }, [open, panel, present])
  return <Frame exiting={!open && present}>{children}</Frame>
}

interface Props {
  open: boolean
  label: string
  backdropLabel: string
  onBackdrop: () => void
  onEscape?: () => void
  className?: string
  drawerRef?: RefObject<HTMLElement | null>
  backdropRef?: RefObject<HTMLButtonElement | null>
  children: ReactNode
}

export function SideDrawer({ open, label, backdropLabel, onBackdrop, onEscape, className = '',
  drawerRef, backdropRef, children }: Props) {
  const local = useRef<HTMLElement>(null)
  const panel = drawerRef ?? local
  // 其它面板的 Escape 处理可能同步触发重渲染，不能在同一事件中换掉监听器。
  const escape = useRef(onEscape)
  useLayoutEffect(() => { escape.current = onEscape }, [onEscape])
  const listen = open && Boolean(onEscape)
  useEffect(() => {
    if (!listen) return
    const dismiss = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.isComposing || event.defaultPrevented) return
      const dialog = event.target instanceof Element && event.target.closest('[role="dialog"], [role="alertdialog"]')
      if (!dialog || dialog === panel.current) escape.current?.()
    }
    document.addEventListener('keydown', dismiss)
    return () => document.removeEventListener('keydown', dismiss)
  }, [listen, panel])
  return <>
    <aside ref={panel} className={`drawer ${className} ${open ? 'show' : ''}`} role="dialog"
      aria-label={label} aria-modal="true" aria-hidden={!open} inert={!open}>
      <SlideContent open={open} panel={panel}>{children}</SlideContent>
    </aside>
    <button type="button" ref={backdropRef} className="drawer-backdrop" aria-label={backdropLabel}
      aria-hidden={!open} inert={!open} disabled={!open} onClick={onBackdrop} />
  </>
}
