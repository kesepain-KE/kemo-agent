import { t as tr, useLanguage } from '../i18n'
import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ChoiceMark, Match, moveChoice, SEARCH_MIN_OPTIONS, spring, useSpringMenu } from '../components/SpringMenu'
import type { SettingsModelOption } from './settingsSupport'
import { useAnchoredPopover } from '../hooks/useAnchoredPopover'
import { KemoIcon } from '../components/KemoIcon'

export function ModelSelectField({
  label,
  value,
  placeholder,
  models,
  enabled,
  onChange,
}: {
  label: string
  value: string
  placeholder: string
  models: SettingsModelOption[]
  enabled: boolean
  onChange: (value: string) => void
}) {
  useLanguage()
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const rootRef = useRef<HTMLDivElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const popoverRef = useRef<HTMLDivElement>(null)
  const searchRef = useRef<HTMLInputElement>(null)
  const position = useAnchoredPopover(open, rootRef, { minWidth: 360, maxHeight: 430 }, popoverRef)
  const popup = useSpringMenu(open, position.top === 'auto' ? 'bottom' : 'top', popoverRef)
  const listboxId = useId()
  const pickerLabel = label === '模型' ? tr('主模型') : label
  const searchable = models.length >= SEARCH_MIN_OPTIONS
  const normalizedQuery = searchable ? query.trim().toLowerCase() : ''
  const filteredModels = models.filter((item) => {
    if (!normalizedQuery) return true
    return `${item.id} ${item.provider_id} ${item.provider_model}`.toLowerCase().includes(normalizedQuery)
  })

  const close = () => {
    setOpen(false)
    triggerRef.current?.focus({ preventScroll: true })
  }

  useLayoutEffect(() => {
    if (!open) return
    if (!searchable) setQuery('')
    const focus = searchRef.current ?? popoverRef.current?.querySelector<HTMLButtonElement>('[role=option]')
    focus?.focus({ preventScroll: true })
  }, [open, searchable])

  useEffect(() => {
    if (!open) return
    const closeOnPointerDown = (event: PointerEvent) => {
      if (!rootRef.current?.contains(event.target as Node)
        && !popoverRef.current?.contains(event.target as Node)) setOpen(false)
    }
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault()
        setOpen(false)
        triggerRef.current?.focus({ preventScroll: true })
      }
    }
    document.addEventListener('pointerdown', closeOnPointerDown)
    document.addEventListener('keydown', closeOnEscape)
    return () => {
      document.removeEventListener('pointerdown', closeOnPointerDown)
      document.removeEventListener('keydown', closeOnEscape)
    }
  }, [open])

  useEffect(() => {
    if (!enabled) setOpen(false)
  }, [enabled])

  if (!enabled) {
    return <input className="config-field" aria-label={label} value={value} placeholder={placeholder} onChange={(event) => onChange(event.target.value)} />
  }

  return <div className={`model-select-wrap ${open ? 'open' : ''}`} ref={rootRef}>
    <div className="model-field-shell">
      <input
        className="config-field model-field-input"
        aria-label={label}
        value={value}
        placeholder={placeholder}
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === 'ArrowDown' || event.key === 'Enter') {
            event.preventDefault()
            setOpen(true)
          }
          if (event.key === 'Escape') setOpen(false)
        }}
      />
      <button
        ref={triggerRef}
        type="button"
        className={`model-picker-trigger ${spring.trigger} ${open ? 'open' : ''}`}
        aria-label={`${pickerLabel}选择模型`}
        aria-controls={open ? listboxId : undefined}
        aria-expanded={open}
        aria-haspopup="listbox"
        onClick={() => { setQuery(''); setOpen((current) => !current) }}
        onKeyDown={event => {
          if (!open && ['ArrowDown', 'ArrowUp'].includes(event.key)) { event.preventDefault(); setQuery(''); setOpen(true) }
        }}
      >
        <span>选择模型</span><KemoIcon className={spring.arrow} name="chevronDown" size={14} />
      </button>
    </div>
    {popup ? createPortal(<div {...popup} className={`model-select-popover config-select-popover ${spring.pop}`} data-filtered={!!query || undefined}
      style={{ ...position, position: 'fixed', zIndex: 85 }} role="dialog" aria-label={`${pickerLabel}模型选择`}>
      <div className="model-select-popover-head">
        <span><strong>{pickerLabel}选择</strong><small>{models[0]?.source === 'chat' ? 'Chat · Provider 模型 API' : tr('KEMO · 内置模型目录')}</small></span>
        <em>{filteredModels.length} 个可用</em>
      </div>
      {searchable && <div className="model-select-search">
        <KemoIcon name="search" size={15} />
        <input ref={searchRef} aria-label={`${pickerLabel}筛选`} value={query} placeholder={tr("搜索模型…")}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={event => moveChoice(event, popoverRef.current)} />
      </div>}
      <div data-choice-scroll className="model-select-options" id={listboxId} role="listbox" aria-label={`${pickerLabel}选项`}
        onKeyDown={event => moveChoice(event, popoverRef.current)}>
        {filteredModels.length ? filteredModels.map((item) => <button
          type="button"
          role="option"
          aria-label={`${item.id} ${item.provider_id}${item.provider_model && item.provider_model !== item.id ? ` · ${item.provider_model}` : ''}`}
          aria-selected={value === item.id}
          className={value === item.id ? 'active' : ''}
          key={`${item.provider_id}:${item.id}`}
          onClick={() => { onChange(item.id); close(); setQuery('') }}
        >
          <span><strong><Match label={item.id} query={query} /></strong><small>{item.provider_id}{item.provider_model && item.provider_model !== item.id ? ` · ${item.provider_model}` : ''}</small></span>
          <ChoiceMark />
        </button>) : <div className="model-select-empty">没有匹配的模型；仍可直接输入模型名。</div>}
      </div>
    </div>, document.body) : null}
  </div>
}

