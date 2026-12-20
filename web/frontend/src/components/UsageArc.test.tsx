import { render } from '@testing-library/react'
import { expect, it } from 'vitest'
import { UsageArc } from './UsageArc'

it('按百分比绘制，空值不冒充零，零值不留下圆头，越界只截断弧长', () => {
  const { container, rerender } = render(<UsageArc percent={NaN} />)
  expect(container).toBeEmptyDOMElement()
  for (const percent of [-10, 0]) {
    rerender(<UsageArc percent={percent} />)
    expect(container.querySelectorAll('path')).toHaveLength(1)
  }
  for (const [percent, offset] of [[27.75, 72.25], [100, 0], [105, 0]]) {
    rerender(<UsageArc percent={percent} />)
    expect(container.querySelector('path[pathLength]')).toHaveAttribute('stroke-dashoffset', String(offset))
  }
})

it('同屏的多个圆弧不共用渐变定义', () => {
  const { container } = render(<><UsageArc percent={50} /><UsageArc percent={75} /></>)
  const ids = Array.from(container.querySelectorAll('linearGradient'), node => node.id)
  expect(new Set(ids).size).toBe(2)
  container.querySelectorAll('path[pathLength]').forEach((node, i) => {
    expect(node.getAttribute('stroke')).toBe('url(#' + ids[i] + ')')
  })
})
