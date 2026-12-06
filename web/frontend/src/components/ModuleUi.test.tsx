import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { RefreshActionButton } from './ModuleUi'

describe('RefreshActionButton', () => {
  it('使用统一刷新图标，在请求期间禁用重复点击并切换提示', () => {
    const onClick = vi.fn()
    const { rerender } = render(<RefreshActionButton
      pending={false}
      label="重新读取"
      pendingLabel="读取中…"
      onClick={onClick}
    />)

    const button = screen.getByRole('button', { name: '重新读取' })
    expect(button.querySelector('.ki-anim-refresh .ki-refresh-ring')).toBeInTheDocument()
    expect(button).toHaveAttribute('aria-busy', 'false')
    fireEvent.click(button)
    expect(onClick).toHaveBeenCalledTimes(1)

    rerender(<RefreshActionButton
      pending
      label="重新读取"
      pendingLabel="读取中…"
      onClick={onClick}
    />)
    const pendingButton = screen.getByRole('button', { name: '读取中…' })
    expect(pendingButton).toBeDisabled()
    expect(pendingButton).toHaveAttribute('aria-busy', 'true')
    fireEvent.click(pendingButton)
    expect(onClick).toHaveBeenCalledTimes(1)

    rerender(<RefreshActionButton
      disabled
      pending={false}
      label="重新读取"
      pendingLabel="读取中…"
      onClick={onClick}
    />)
    expect(button).toBeDisabled()
    expect(button).toHaveAttribute('aria-busy', 'false')
  })
})
