import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { expect, it } from 'vitest'

it('侧边栏悬停和键盘聚焦不显示链接下划线，不影响正文链接', () => {
  const production = readFileSync(resolve(process.cwd(), 'src/reference/styles/production.css'), 'utf8')
  const rule = production.match(/\.sidebar \.nav-item:hover, \.sidebar \.nav-item:focus-visible\s*\{([^}]*)\}/)?.[1] ?? ''
  expect(rule).toContain('text-decoration: none')
  const base = readFileSync(resolve(process.cwd(), 'src/reference/styles/base.css'), 'utf8')
  expect(base).toContain('a:hover { text-decoration: underline')
})

it('浅深色正文与语义文字在面板、侧栏和画布上保持可读', () => {
  const [light, dark] = readFileSync(resolve(process.cwd(), 'src/reference/styles/tokens.css'), 'utf8').split('\n[data-theme="dark"] {')
  for (const theme of [light, dark]) {
    const luminance = (key: string): number => {
      if (key === 'bg-sidebar' && theme.includes('--bg-sidebar: var(--bg-sunken)')) key = 'bg-sunken'
      const hex = theme.match(new RegExp('--' + key + ': #([a-f0-9]{6});'))![1]
      return [0.2126, 0.7152, 0.0722].reduce((sum, weight, channel) => {
        const value = parseInt(hex.slice(channel * 2, channel * 2 + 2), 16) / 255
        return sum + weight * (value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4)
      }, 0)
    }
    for (const fg of ['text-primary', 'text-secondary', 'text-tertiary', 'text-faint', 'info', 'danger', 'warning', 'success']) {
      for (const bg of ['bg-app', 'bg-surface', 'bg-raised', 'bg-sunken', 'bg-inset', 'bg-sidebar', 'canvas-start', 'canvas-end']) {
        const a = luminance(fg), b = luminance(bg)
        expect((Math.max(a, b) + .05) / (Math.min(a, b) + .05), fg + '/' + bg).toBeGreaterThanOrEqual(4.5)
      }
    }
  }
})
