import { fireEvent, render, screen, within } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { RecentSessionFilter } from './RecentSessionFilter'

vi.mock('../hooks/useHistoryTags', () => ({
  useHistoryTags: () => ({ tags: {}, rows: [{ id: 42, name: 'tag' }], search: '' }),
}))

it('cycles focus across filter options and returns to the trigger on Escape', () => {
  const onChange = vi.fn()
  render(<RecentSessionFilter user="alice" inactive={false} value={{ favorite: false, pinned: false }} onChange={onChange} />)
  const trigger = screen.getByRole('button')
  fireEvent.click(trigger)
  const panel = within(screen.getByRole('dialog'))
  const first = panel.getAllByRole('button')[0]
  const tag = panel.getByRole('button', { name: 'tag' })
  expect(first).toHaveFocus()
  fireEvent.keyDown(first, { key: 'Tab', shiftKey: true })
  expect(tag).toHaveFocus()
  fireEvent.click(tag)
  expect(onChange).toHaveBeenCalledWith({ pinned: false, favorite: false, tagId: 42 })
  fireEvent.keyDown(tag, { key: 'Tab' })
  expect(first).toHaveFocus()
  fireEvent.keyDown(first, { key: 'Escape' })
  expect(trigger).toHaveFocus()
})
