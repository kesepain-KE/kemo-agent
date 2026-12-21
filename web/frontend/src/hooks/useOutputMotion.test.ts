import { renderHook } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { ChatItem } from '../types/api'
import { useOutputMotion } from './useOutputMotion'

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

it('新工具按出现顺序错峰且封顶，历史快照、回执、正文增量不重播', () => {
  vi.spyOn(performance, 'now').mockReturnValue(100.25)
  vi.stubGlobal('matchMedia', () => ({ matches: true }))
  const root = document.createElement('div')
  const scroll = { current: root }
  const play = vi.fn()
  const detail = vi.fn()
  const base: ChatItem[] = [{ id: 'old', kind: 'tool', callId: 'old', name: 'file', status: 'running' }]
  const live: ChatItem[] = [...base, ...Array.from({ length: 7 }, (_, i) => ({
    id: 't' + i, kind: 'tool' as const, callId: String(i), name: 'file', status: 'running' as const,
  })), { id: 'text', kind: 'message', role: 'assistant', content: '开头' }]
  for (const item of live) {
    const card = document.createElement('article')
    card.dataset.outputId = item.id
    card.animate = play
    if (item.id === 't1') {
      card.className = 'tool-call'
      const head = document.createElement('button')
      head.className = 'tool-call-head'
      for (const part of ['copy', 'summary', 'meta']) {
        const span = document.createElement('span')
        span.className = 'tool-call-' + part
        span.animate = detail
        head.append(span)
      }
      card.append(head)
    }
    root.append(card)
  }
  const { rerender } = renderHook((items: ChatItem[]) => useOutputMotion(scroll, items, base, false), { initialProps: base })
  expect(play).not.toHaveBeenCalled()
  rerender(live)
  expect(play.mock.calls.map(([, timing]) => timing.delay)).toEqual([0, 52, 104, 156, 208, 260, 260, 260])
  expect(detail.mock.calls.map(([, timing]) => timing.delay - 52)).toEqual([80, 115, 150])
  rerender(live.map(item => item.kind === 'tool' ? { ...item, status: 'success' }
    : item.kind === 'message' ? { ...item, content: '开头和后续' } : item))
  expect(play).toHaveBeenCalledTimes(8)
  expect(detail).toHaveBeenCalledTimes(3)
})
