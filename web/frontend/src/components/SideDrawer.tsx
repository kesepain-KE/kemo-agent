import { useEffect, useLayoutEffect, useRef, type ReactNode, type RefObject } from 'react'
import { useTransitionPresence } from '../hooks/useTransitionPresence'
import { ExitFrame } from './ExitFrame'

export function SlideContent({ open, panel, children }: {
  open: boolean; panel: RefObject<HTMLElement | null>; children: ReactNode
}) {
  const present = useTransitionPresence(open, panel, 'transform')
  return <ExitFrame exiting={!open && present}>{children}</ExitFrame>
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
