import { fireEvent, render } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { HistoryCalendar } from './HistoryCalendar'

it('follows a changed selected month and preserves roving focus without submitting', () => {
  const onChange = vi.fn()
  const props = { today: '2026-12-22', onChange }
  const view = render(<HistoryCalendar {...props} selected="2026-10-01" />)
  const day = (date: string) => view.container.querySelector<HTMLButtonElement>('[data-date="' + date + '"]')!
  day('2026-10-01').focus()
  view.rerender(<HistoryCalendar {...props} selected="2026-11-30" />)
  expect(day('2026-11-30')).toHaveFocus()
  expect(day('2026-11-30')).toHaveAttribute('tabindex', '0')
  fireEvent.keyDown(day('2026-11-30'), { key: 'ArrowRight' })
  expect(day('2026-12-01')).toHaveFocus()
  expect(onChange).not.toHaveBeenCalled()
})
