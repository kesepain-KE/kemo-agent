import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

const css = readFileSync(resolve(process.cwd(), 'src/components/UserMessageNavigator.module.css'), 'utf8')
const component = readFileSync(resolve(process.cwd(), 'src/components/UserMessageNavigator.tsx'), 'utf8')

describe('用户消息历史面板布局合同', () => {
  it('组件直接导入样式，面板脱离正文布局且关闭时不阻挡消息操作', () => {
    expect(component).toContain("import styles from './UserMessageNavigator.module.css'")
    const rule = css.match(/\.navigator\s*\{([^}]*)\}/)?.[1] ?? ''
    expect(rule).toContain('position: absolute')
    expect(rule).toContain('pointer-events: none')
    // 只有可交互的触发器和面板恢复指针事件
    expect(css.match(/\.trigger\s*\{([^}]*)\}/)?.[1]).toContain('pointer-events: auto')
    expect(css.match(/\.panel\s*\{([^}]*)\}/)?.[1]).toContain('pointer-events: auto')
  })

  it('面板是圆角容器，搜索在顶部、列表在下，列表独立滚动', () => {
    const panel = css.match(/\.panel\s*\{([^}]*)\}/)?.[1] ?? ''
    expect(panel).toContain('border-radius: var(--r-xl)')
    expect(panel).toContain('flex-direction: column')
    expect(panel).toContain('max-height')
    // 列表承担滚动，面板本身不滚
    const list = css.match(/\.list\s*\{([^}]*)\}/)?.[1] ?? ''
    expect(list).toContain('overflow-y: auto')
    expect(list).toContain('min-height: 0')
    expect(panel).not.toContain('overflow-y')
  })

  it('列表项单行截断，完整原文通过 title 保留', () => {
    const item = css.match(/\.itemText\s*\{([^}]*)\}/)?.[1] ?? ''
    expect(item).toContain('text-overflow: ellipsis')
    expect(item).toContain('white-space: nowrap')
    expect(item).toContain('overflow: hidden')
    expect(component).toContain('title={marker.content}')
  })

  it('搜索框带占位提示与图标，聚焦不改变布局', () => {
    expect(component).toContain('placeholder="搜索本对话的用户消息"')
    expect(css.match(/\.search:focus\s*\{([^}]*)\}/)?.[1]).toContain('outline: none')
    expect(css.match(/\.searchIcon\s*\{([^}]*)\}/)?.[1]).toContain('pointer-events: none')
  })

  it('状态文字只对辅助技术可见，视觉令牌全部来自当前主题', () => {
    expect(css.match(/\.status\s*\{([^}]*)\}/)?.[1]).toContain('clip-path: inset(50%)')
    expect(css).toContain('var(--accent)')
    expect(css).toContain('var(--bg-raised)')
    expect(css).not.toMatch(/#[a-f0-9]{3,8}\b/i)
  })

  it('窄屏与减少动效时仍然可用', () => {
    expect(css).toContain('@media (max-width: 600px)')
    expect(css).toContain('@media (prefers-reduced-motion: reduce)')
    expect(css).not.toMatch(/\.navigator\s*\{[^}]*display:\s*none/)
  })
})
