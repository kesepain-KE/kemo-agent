import { act, fireEvent, render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { SideDrawer } from './SideDrawer'

function drawer(open: boolean, title = '原列表', close = vi.fn()) {
  return <SideDrawer open={open} label="详情" backdropLabel="关闭详情" onBackdrop={close} onEscape={close}>
    {open && <h2>{title}</h2>}
  </SideDrawer>
}

function slide(panel: HTMLElement) {
  let finish!: () => void
  const finished = new Promise<void>(resolve => { finish = resolve })
  Object.defineProperty(panel, 'getAnimations', {
    configurable: true, value: () => [{ transitionProperty: 'transform', finished }],
  })
  return finish
}

it('收起立即禁用面板和遮罩，滑完才释放列表', async () => {
  const { rerender } = render(drawer(true))
  const panel = screen.getByRole('dialog')
  const backdrop = screen.getByRole('button', { name: '关闭详情' })
  const finish = slide(panel)
  rerender(drawer(false))
  expect(panel).toHaveAttribute('inert')
  expect(panel).toHaveAttribute('aria-hidden', 'true')
  expect(backdrop).toBeDisabled()
  expect(backdrop).toHaveAttribute('aria-hidden', 'true')
  expect(panel).toHaveTextContent('原列表')
  await act(async () => finish())
  expect(panel).toBeEmptyDOMElement()
})

it('中途重开时旧过渡不能清空新列表，遮罩和 Esc 仍可使用', async () => {
  const close = vi.fn()
  const { rerender } = render(drawer(true))
  const panel = screen.getByRole('dialog')
  const finish = slide(panel)
  rerender(drawer(false))
  rerender(drawer(true, '新列表', close))
  await act(async () => finish())
  expect(panel).toHaveTextContent('新列表')
  expect(panel).not.toHaveAttribute('inert')
  fireEvent.keyDown(panel, { key: 'Escape', isComposing: true })
  expect(close).not.toHaveBeenCalled()
  fireEvent.keyDown(document, { key: 'Escape' })
  fireEvent.click(screen.getByRole('button', { name: '关闭详情' }))
  expect(close).toHaveBeenCalledTimes(2)
})

it('没有位移动画时立即卸载，不等待定时器', () => {
  const { rerender } = render(drawer(true))
  const panel = screen.getByRole('dialog')
  rerender(drawer(false))
  expect(panel).toBeEmptyDOMElement()
})
