import { act, renderHook } from '@testing-library/react'
import { expect, it } from 'vitest'
import { useAnchoredPopover } from './useAnchoredPopover'
import { useTransitionPresence } from './useTransitionPresence'

it('flips an anchored popover above a trigger near the bottom edge', () => {
  const trigger = document.createElement('button')
  trigger.getBoundingClientRect = () => new DOMRect(45, window.innerHeight - 44, 58, 32)
  const ref = { current: trigger }
  const view = renderHook(() => useAnchoredPopover(true, ref, { minWidth: 188, maxHeight: 300 }))
  expect(view.result.current).toMatchObject({ top: 'auto', bottom: 52, width: 188 })
})

it('a superseded exit transition cannot unmount a reopened menu', async () => {
  const element = document.createElement('div')
  const ref = { current: element }
  let finish!: () => void
  const finished = new Promise<void>(resolve => { finish = resolve })
  Object.defineProperty(element, 'getAnimations', { value: () => [{ transitionProperty: 'opacity', finished }] })
  const view = renderHook((open) => useTransitionPresence(open, ref, 'opacity'), { initialProps: true })
  view.rerender(false)
  expect(view.result.current).toBe(true)
  view.rerender(true)
  await act(async () => { finish(); await finished })
  expect(view.result.current).toBe(true)
  await act(async () => { view.rerender(false) })
  expect(view.result.current).toBe(false)
})
