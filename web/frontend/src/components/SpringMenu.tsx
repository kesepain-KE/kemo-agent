// Lucian UX/UI Prompt #430 · MIT License (c) 2026 Seokwoooo · https://lucianlabs.dev/uxui-prompt/#430
import { useEffect, useId, useRef, useState, type KeyboardEvent, type RefObject } from 'react'
import { useAnchoredPopover } from '../hooks/useAnchoredPopover'
import { useTransitionPresence } from '../hooks/useTransitionPresence'
import styles from './SpringMenu.module.css'

export { styles as spring }
export const SEARCH_MIN_OPTIONS = 5

const exitProperties = ['transform', 'opacity'] as const

export function useSpringMenu<T extends HTMLElement = HTMLDivElement>(
  open: boolean, edge: 'top' | 'bottom', panel?: RefObject<T | null>,
) {
  const local = useRef<T>(null)
  const ref = panel ?? local
  const present = useTransitionPresence(open, ref, exitProperties)
  return present ? { ref, 'data-edge': edge, inert: !open, 'aria-hidden': !open } : null
}

export type ChoicePosition = Parameters<typeof useAnchoredPopover>[2]

export function useChoice<T extends HTMLSelectElement | HTMLButtonElement>(disabled: boolean, layout: ChoicePosition) {
  const trigger = useRef<T>(null)
  const panel = useRef<HTMLDivElement>(null)
  const id = useId()
  const [expanded, setExpanded] = useState(false)
  const [picked, setPicked] = useState(false)
  const open = expanded && !disabled
  const position = useAnchoredPopover(open, trigger, layout, panel)
  const popup = useSpringMenu(open, position.top === 'auto' ? 'bottom' : 'top', panel)

  useEffect(() => {
    if (!open) { setExpanded(false); return }
    const outside = (event: Event) => {
      const node = event.target as Node
      if (!trigger.current?.contains(node) && !panel.current?.contains(node)) setExpanded(false)
    }
    const escape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== 'Escape' || event.isComposing) return
      event.preventDefault()
      event.stopPropagation()
      setExpanded(false)
      trigger.current?.focus({ preventScroll: true })
    }
    document.addEventListener('pointerdown', outside, true)
    document.addEventListener('focusin', outside, true)
    document.addEventListener('keydown', escape, true)
    return () => {
      document.removeEventListener('pointerdown', outside, true)
      document.removeEventListener('focusin', outside, true)
      document.removeEventListener('keydown', escape, true)
    }
  }, [open])

  const close = (commit = false) => {
    setPicked(commit)
    setExpanded(false)
    trigger.current?.focus({ preventScroll: true })
  }
  const toggle = () => {
    if (disabled) return
    setPicked(false)
    setExpanded(!open)
  }
  const attributes = {
    'aria-haspopup': 'listbox' as const, 'aria-expanded': open, 'aria-controls': popup ? id : undefined,
    'data-picked': picked || undefined, ref: trigger,
  }
  return { id, panel, trigger, attributes, toggle, close, open, position, popup, picked }
}

export function ChoiceMark() {
  return <svg className={styles.check} viewBox="0 0 24 24" aria-hidden="true">
    <path d="m5 12.5 4.5 4.5L19 7.5" />
  </svg>
}

export function Match({ label, query }: { label: string; query: string }) {
  const text = query.trim().toLocaleLowerCase()
  const start = text ? label.toLocaleLowerCase().indexOf(text) : -1
  if (start === -1) return label
  return <>{label.slice(0, start)}<mark>{label.slice(start, start + text.length)}</mark>{label.slice(start + text.length)}</>
}

// 带额外操作的选择面板用真实按钮保留 Tab 顺序，搜索框中的 Home/End 留给文本编辑。
export function moveChoice(event: KeyboardEvent, panel: HTMLElement | null, selector = 'button[role="option"]') {
  if (!panel || event.nativeEvent.isComposing || !['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return
  if (event.target instanceof HTMLInputElement && !event.key.startsWith('Arrow')) return
  const buttons = [...panel.querySelectorAll<HTMLButtonElement>(selector)].filter(button => !button.disabled)
  if (!buttons.length) return
  const index = buttons.indexOf(document.activeElement as HTMLButtonElement)
  const last = buttons.length - 1
  const next = event.key === 'Home' ? 0 : event.key === 'End' ? last
    : event.key === 'ArrowDown' ? (index + 1) % buttons.length : index <= 0 ? last : index - 1
  event.preventDefault()
  buttons[next].focus()
}
