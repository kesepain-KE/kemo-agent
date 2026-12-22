import { useEffect, useId, useRef, useState } from 'react'
import { t } from '../i18n'
import { spring, useSpringMenu } from './SpringMenu'
import type { GuidanceMode } from '../types/api'
import { KemoIcon } from './KemoIcon'

const actions = [
  ['interrupt', '本轮引导', 'compass', 'Ctrl'],
  ['background', '延迟引导', 'clock', 'Alt'],
  ['queue', '下一轮跟进', 'send', ''],
] as const

export function GuidanceActions({ onGuide, onQueue }: {
  onGuide: (mode: GuidanceMode) => void
  onQueue: () => void
}) {
  const [open, setOpen] = useState(false)
  const anchor = useRef<HTMLDivElement>(null)
  const toggle = useRef<HTMLButtonElement>(null)
  const id = useId()
  const popup = useSpringMenu(open, 'bottom')
  useEffect(() => {
    if (!open) return
    const outside = (event: PointerEvent) => {
      if (!anchor.current?.contains(event.target as Node)) setOpen(false)
    }
    document.addEventListener('pointerdown', outside)
    return () => document.removeEventListener('pointerdown', outside)
  }, [open])
  return <div className="guidance-actions" ref={anchor}
    onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget)) setOpen(false) }}
    onKeyDown={event => {
      if (open && event.key === 'Escape') {
        event.stopPropagation()
        setOpen(false)
        toggle.current?.focus()
      }
    }}>
    <button ref={toggle} type="button" className="send-btn is-guide" data-action="guide"
      aria-label={t('引导当前轮')} title={t('引导当前轮')} aria-expanded={open}
      aria-controls={open ? id : undefined} onClick={() => setOpen(!open)}>
      <KemoIcon name={open ? 'close' : 'compass'} size={20} />
    </button>
    {popup && <div {...popup} className={`guidance-choices ${spring.pop}`} role="group" id={id} aria-label={t('引导当前轮')}>
      {actions.map(([mode, label, icon, modifier]) =>
        <button data-choice-row key={mode} type="button" className="menu-item" aria-label={t(label)} onClick={() => {
          setOpen(false)
          toggle.current?.focus()
          if (mode === 'queue') onQueue()
          else onGuide(mode)
        }}>
          <KemoIcon name={icon} />{t(label)}
          <kbd>{modifier && modifier + '+'}Enter</kbd>
        </button>)}
    </div>}
  </div>
}
