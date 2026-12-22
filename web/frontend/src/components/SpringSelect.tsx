// Lucian UX/UI Prompt #430 · MIT License (c) 2026 Seokwoooo · https://lucianlabs.dev/uxui-prompt/#430
import { useLayoutEffect, useRef, useState, type KeyboardEvent, type ReactNode, type SelectHTMLAttributes } from 'react'
import { createPortal } from 'react-dom'
import { ChevronDown, Search } from 'lucide-react'
import { t } from '../i18n'
import { ChoiceMark, Match, moveChoice, SEARCH_MIN_OPTIONS, spring, useChoice, type ChoicePosition } from './SpringMenu'

type SelectProps = SelectHTMLAttributes<HTMLSelectElement>

// 真实 select 始终负责表单值、校验、label 和 change 事件。常驻的多选框并非下拉菜单。
export function SpringSelect(props: SelectProps) {
  if (props.multiple || (props.size ?? 1) > 1) return <select {...props} />
  return <SearchableSelect {...props} />
}

function SearchableSelect({ className, children, ...props }: SelectProps) {
  const menu = useChoice<HTMLSelectElement>(!!props.disabled, { minWidth: 220, maxHeight: 330, align: 'start' })
  const { id, trigger, open, popup, toggle, close } = menu
  const input = useRef<HTMLInputElement>(null)
  const list = useRef<HTMLDivElement>(null)
  const [items, setItems] = useState<HTMLOptionElement[]>([])
  const [search, setSearch] = useState<string | null>(null)
  const searchable = items.length >= SEARCH_MIN_OPTIONS
  const query = searchable ? search ?? '' : ''
  const [active, setActive] = useState<number>()
  const [announcement, setAnnouncement] = useState('')
  useLayoutEffect(() => {
    if (!open) return
    const select = trigger.current
    if (select) setItems(Array.from(select.options).filter(option => !option.hidden))
  }, [open, children, props.value, trigger])
  useLayoutEffect(() => {
    if (!open) return
    setActive(undefined)
    setSearch(null)
    setAnnouncement('')
    const target = input.current ?? list.current
    target?.focus({ preventScroll: true })
  }, [open, searchable])

  const filter = query.trim().toLocaleLowerCase()
  const shown = filter ? items.filter(item => item.label.toLocaleLowerCase().includes(filter)) : items
  const enabled = shown.filter(item => !item.matches(':disabled'))
  const selected = filter ? undefined : enabled.find(item => item.selected)
  const current = enabled.find(item => item.index === active) ?? selected ?? enabled[0]
  const activeId = current ? id + '-' + current.index : undefined
  useLayoutEffect(() => {
    if (open && activeId) document.getElementById(activeId)?.scrollIntoView?.({ block: 'nearest' })
  }, [open, activeId, filter])

  const choose = (item: HTMLOptionElement) => {
    const select = trigger.current
    if (!select || !select.contains(item) || select.disabled || item.matches(':disabled')) return
    if (!item.selected) {
      select.selectedIndex = item.index
      select.dispatchEvent(new Event('input', { bubbles: true }))
      select.dispatchEvent(new Event('change', { bubbles: true }))
    }
    setAnnouncement(item.label)
    close(true)
  }
  const navigate = (event: KeyboardEvent<HTMLInputElement | HTMLDivElement>) => {
    if (event.nativeEvent.isComposing) return
    if (event.key === 'Tab') { close(); return }
    const confirm = event.key === 'Enter' || (!searchable && event.key === ' ')
    if (!confirm && !['ArrowDown', 'ArrowUp'].includes(event.key)) return
    event.preventDefault()
    if (!current) return
    if (confirm) { choose(current); return }
    const next = (enabled.indexOf(current) + (event.key === 'ArrowDown' ? 1 : -1) + enabled.length) % enabled.length
    setActive(enabled[next].index)
  }

  return <>
    <select {...props} {...menu.attributes} className={`${className ?? ''} ${spring.trigger} ${spring.native}`}
      onMouseDown={event => {
        props.onMouseDown?.(event)
        if (event.button === 0) event.preventDefault()
      }}
      onClick={event => {
        props.onClick?.(event)
        if (event.defaultPrevented) return
        event.preventDefault()
        toggle()
      }}
      onKeyDown={event => {
        props.onKeyDown?.(event)
        if (event.defaultPrevented || event.nativeEvent.isComposing) return
        if (['ArrowDown', 'ArrowUp', 'Enter', ' ', 'F4'].includes(event.key)) {
          event.preventDefault()
          toggle()
        }
      }}>{children}</select>
    {announcement && createPortal(<span className={spring.live} role="status">{announcement}</span>,
      trigger.current?.closest('dialog') ?? document.body)}
    {popup && createPortal(<div {...popup} className={`${spring.pop} ${spring.searchMenu}`} style={menu.position}
      data-picked={menu.picked || undefined} data-filtered={search !== null || undefined}
      onMouseDown={event => { if (event.target !== input.current) event.preventDefault() }}>
      {searchable && <label className={spring.search}>
        <Search size={14} aria-hidden="true" />
        <input ref={input} type="text" role="combobox" aria-label={t('搜索选项')} placeholder={t('搜索选项')}
          value={query} autoComplete="off" spellCheck={false} aria-autocomplete="list" aria-expanded={open}
          aria-controls={id} aria-activedescendant={activeId} onKeyDown={navigate}
          onChange={event => { setSearch(event.target.value); setActive(undefined) }} />
      </label>}
      <div ref={list} className={spring.list} role="listbox" id={id} aria-labelledby={props['aria-labelledby']}
        aria-label={props['aria-label'] || t('搜索选项')}
        tabIndex={searchable ? undefined : -1} aria-activedescendant={searchable ? undefined : activeId}
        onKeyDown={searchable ? undefined : navigate} data-choice-scroll data-compact={!searchable || undefined}>
        {shown.map(item => <div className={spring.option} key={item.index} id={id + '-' + item.index}
          role="option" aria-label={item.label} aria-selected={item.selected} aria-disabled={item.matches(':disabled') || undefined}
          data-active={current === item || undefined} title={item.title || item.label}
          onPointerMove={event => { if (event.pointerType !== 'touch' && current !== item && !item.matches(':disabled')) setActive(item.index) }}
          onClick={() => choose(item)}>
          <b lang={item.lang || undefined} dir={item.dir || 'auto'}><Match label={item.label} query={query} /></b>
          <ChoiceMark />
        </div>)}
      </div>
      {!shown.length && <div role="status" className={spring.empty}>{t('没有匹配的选项')}</div>}
    </div>, trigger.current?.closest('dialog') ?? document.body)}
  </>
}

interface ChoiceProps<T extends string> {
  label: string
  listLabel: string
  value: T
  options: readonly { value: T; title: string; description: string }[]
  onChange: (value: T) => void
  children: ReactNode
  disabled?: boolean
  prefix?: ReactNode
  layout?: ChoicePosition
  containerClass?: string
  triggerClass?: string
  menuClass?: string
}

// 带说明的短列表保留按钮语义和既有布局；与表单选择共用定位、关闭与选中反馈。
export function ChoiceSelect<T extends string>({ label, listLabel, value, options, onChange, children, prefix,
  disabled, layout, containerClass = 'config-select-wrap', triggerClass = 'config-select-trigger ' + spring.rich,
  menuClass = 'config-select-popover' }: ChoiceProps<T>) {
  const menu = useChoice<HTMLButtonElement>(!!disabled, layout ?? { minWidth: 260, maxHeight: 360 })
  const { attributes, open, panel, popup, toggle, close } = menu
  useLayoutEffect(() => {
    if (!open) return
    const selected = panel.current?.querySelector<HTMLButtonElement>('[aria-selected=true]')
      ?? panel.current?.querySelector('button')
    selected?.focus({ preventScroll: true })
    selected?.scrollIntoView?.({ block: 'nearest' })
  }, [open, panel])
  const state = open ? ' open' : ''
  return <div className={containerClass + state}>
    <button {...attributes} type="button" role="combobox" aria-label={label} disabled={disabled}
      className={triggerClass + ' ' + spring.trigger + state} onClick={toggle}
      onKeyDown={event => {
        if (!open && ['ArrowUp', 'ArrowDown'].includes(event.key)) { event.preventDefault(); toggle() }
      }}>
      {prefix}<span key={value} className={spring.value}>{children}</span>
      <ChevronDown className={spring.arrow} aria-hidden="true" size={16} />
    </button>
    {popup && createPortal(<div {...popup} id={menu.id} className={menuClass + ' ' + spring.pop}
      style={menu.position} role="listbox" aria-label={listLabel} data-picked={menu.picked || undefined}
      onKeyDown={event => {
        if (event.key === 'Tab') close()
        else moveChoice(event, panel.current)
      }}>
      {options.map(option => <button type="button" key={option.value} role="option"
        aria-selected={value === option.value} className={value === option.value ? 'active' : ''}
        onClick={() => { onChange(option.value); close(true) }}>
        <span><strong>{option.title}</strong><small>{option.description}</small></span><ChoiceMark />
      </button>)}
    </div>, document.body)}
  </div>
}
