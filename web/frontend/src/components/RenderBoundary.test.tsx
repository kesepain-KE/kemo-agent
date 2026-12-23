import { fireEvent, render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { RenderBoundary } from './RenderBoundary'

it('isolates a failed turn and retries without remounting the composer', () => {
  const errors = vi.spyOn(console, 'error').mockImplementation(() => {})
  let fail = true
  function Preview() {
    if (fail) throw new Error('preview unavailable')
    return <span>ready</span>
  }
  try {
    render(<><RenderBoundary><Preview /></RenderBoundary><textarea defaultValue="unsent" /></>)
    const composer = screen.getByRole('textbox')
    fail = false
    fireEvent.click(screen.getByRole('button'))
    expect(screen.getByText('ready')).toBeVisible()
    expect(screen.getByRole('textbox')).toBe(composer)
    expect(composer).toHaveValue('unsent')
  } finally {
    errors.mockRestore()
  }
})
