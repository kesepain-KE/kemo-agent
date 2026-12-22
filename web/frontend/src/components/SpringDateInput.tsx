// Lucian UX/UI Prompt #430 · MIT License (c) 2026 Seokwoooo · https://lucianlabs.dev/uxui-prompt/#430
import { useLayoutEffect, useRef, useState, type InputHTMLAttributes } from 'react'
import { createPortal } from 'react-dom'
import { CalendarDays } from 'lucide-react'
import { t } from '../i18n'
import { HistoryCalendar, shanghaiDateValue } from './HistoryCalendar'
import { spring, useChoice } from './SpringMenu'

interface Props extends InputHTMLAttributes<HTMLInputElement> {
  label: string
  type?: 'date' | 'datetime-local'
  onValue: (value: string) => void
}

// 原生输入保留手动编辑、时间精度和表单校验，日历仅替换日期部分。
export function SpringDateInput({ label, type = 'date', onValue, ...props }: Props) {
  const field = useRef<HTMLInputElement>(null)
  const menu = useChoice<HTMLButtonElement>(!!props.disabled, { minWidth: 306, maxHeight: 430 })
  const { open, panel, toggle, close, popup } = menu
  const [value, setValue] = useState('')
  const [date, time] = value.split('T')
  const title = label + ' · ' + t('日历')
  useLayoutEffect(() => {
    if (open) setValue(field.current?.value ?? '')
  }, [open])
  useLayoutEffect(() => {
    if (!open) return
    const day = panel.current?.querySelector<HTMLButtonElement>('[data-date][aria-pressed=true]')
      ?? panel.current?.querySelector<HTMLButtonElement>('[aria-current=date]')
    day?.focus({ preventScroll: true })
  }, [open, panel, date])
  const choose = (next: string) => {
    const input = field.current
    if (!input) return
    input.value = next && type === 'datetime-local' ? next + 'T' + (time || '00:00') : next
    onValue(input.value)
    close(true)
  }
  return <span className={spring.dateField}>
    <input ref={field} type={type} {...props} onChange={event => onValue(event.target.value)}
      onKeyDown={event => {
        if (event.key === 'F4' || (event.altKey && event.key === 'ArrowDown')) {
          event.preventDefault()
          toggle()
        }
      }} />
    <button {...menu.attributes} type="button" aria-haspopup="dialog" aria-label={title}
      disabled={props.disabled} className={spring.trigger} onClick={toggle}>
      <CalendarDays size={16} aria-hidden="true" />
    </button>
    {popup && createPortal(<div {...popup} className={spring.pop + ' ' + spring.calendar}
      style={menu.position} id={menu.id} role="dialog" aria-label={title} data-picked={menu.picked || undefined}>
      <HistoryCalendar key={date} today={shanghaiDateValue()} selected={date} onChange={choose} allowFuture />
    </div>, field.current?.closest('dialog') ?? document.body)}
  </span>
}
