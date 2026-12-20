import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

const css = readFileSync(resolve(process.cwd(), 'src/components/UserMessageNavigator.module.css'), 'utf8')
const component = readFileSync(resolve(process.cwd(), 'src/components/UserMessageNavigator.tsx'), 'utf8')

describe('用户消息历史面板布局合同', () => {
  it('组件直接导入样式，容器不拦指针，只有胶囊与面板可交互', () => {
    expect(component).toContain("import styles from './UserMessageNavigator.module.css'")
    const rule = css.match(/\.navigator\s*\{([^}]*)\}/)?.[1] ?? ''
    expect(rule).toContain('position: absolute')
    expect(rule).toContain('pointer-events: none')
    expect(css.match(/\.hotspot\s*\{([^}]*)\}/)?.[1]).toContain('pointer-events: auto')
    expect(css.match(/\.panel\s*\{([^}]*)\}/)?.[1]).toContain('pointer-events: auto')
  })

  it('胶囊外壳在未悬停时可见，热区与胶囊等大，轮次数字位于底部', () => {
    const hotspot = css.match(/\.hotspot\s*\{([^}]*)\}/)?.[1] ?? ''
    expect(hotspot).toContain('width: 32px')
    expect(hotspot).toContain('height: min(128px, 40vh)')
    expect(hotspot).toContain('border-radius: var(--r-full)')
    expect(hotspot).toContain('background: color-mix(in srgb, var(--bg-app) 75%, transparent)')
    expect(hotspot).toContain('backdrop-filter: blur(8px)')
    expect(hotspot).toContain('box-shadow: inset 0 0 0 1px var(--border-subtle)')
    const label = css.match(/\.triggerLabel\s*\{([^}]*)\}/)?.[1] ?? ''
    expect(label).toContain('position: absolute')
    expect(label).toContain('bottom: 2px')
  })

  it('胶囊内的细竖线与强调色横向指示头显示轮次位置', () => {
    const progress = css.match(/^\.progress\s*\{([^}]*)\}/m)?.[1] ?? ''
    expect(progress).toContain('position: relative')
    expect(progress).toContain('width: 3px')
    expect(progress).toContain('height: calc(100% - 34px)')
    expect(progress).toContain('background: var(--border)')
    const thumb = css.match(/^\.thumb\s*\{([^}]*)\}/m)?.[1] ?? ''
    expect(thumb).toContain('width: 16px')
    expect(thumb).toContain('height: 5px')
    expect(thumb).toContain('background: var(--accent)')
    expect(thumb).toContain('top: var(--round-progress)')
    expect(component).toContain("'--round-progress':")
    expect(css.match(/\.loading\s+\.thumb\s*\{([^}]*)\}/)?.[1])
      .toContain('animation: pulse .9s ease-in-out infinite alternate')
    expect(css).toContain('@keyframes pulse')
  })

  it('悬停即闪现：热区与面板各自绑定进入/离开，触屏走独立分支', () => {
    expect(component).toContain('onPointerEnter={handlePointerEnter}')
    expect(component).toContain('onPointerLeave={handlePointerLeave}')
    const hotspotBlock = component.slice(component.indexOf('user-message-hotspot'), component.indexOf('role="dialog"'))
    expect(hotspotBlock).toContain('onPointerEnter')
    expect(hotspotBlock).toContain('onPointerLeave')
    expect(component).toContain('CLOSE_DELAY_MS')
    // 触屏没有可靠的离开语义，不能依赖 hover
    expect(component).toContain("event.pointerType === 'touch'")
  })

  it('面板顶边固定且高度固定，搜索框不随命中数位移', () => {
    const panel = css.match(/\.panel\s*\{([^}]*)\}/)?.[1] ?? ''
    expect(panel).toContain('top: 10%')
    expect(panel).toContain('height: min(520px, 72vh)')
    // 垂直居中会让高度变化推动搜索框，必须不存在
    expect(panel).not.toContain('translateY')
    expect(panel).not.toContain('top: 50%')
    // 搜索行与汇总行不参与伸缩，结果区独占剩余空间
    expect(css.match(/\.searchRow\s*\{([^}]*)\}/)?.[1]).toContain('flex: none')
    expect(css.match(/\.summary\s*\{([^}]*)\}/)?.[1]).toContain('flex: none')
    expect(css.match(/\.list\s*\{([^}]*)\}/)?.[1]).toContain('flex: 1')
  })

  it('面板是圆角容器，搜索在顶部、列表在下，列表独立滚动', () => {
    const panel = css.match(/\.panel\s*\{([^}]*)\}/)?.[1] ?? ''
    expect(panel).toContain('border-radius: var(--r-xl)')
    expect(panel).toContain('flex-direction: column')
    const list = css.match(/\.list\s*\{([^}]*)\}/)?.[1] ?? ''
    expect(list).toContain('overflow-y: auto')
    expect(list).toContain('min-height: 0')
    expect(panel).not.toContain('overflow-y')
  })

  it('内部卡片四周留白，边框不与容器边框贴死', () => {
    const item = css.match(/\.item\s*\{([^}]*)\}/)?.[1] ?? ''
    const list = css.match(/\.list\s*\{([^}]*)\}/)?.[1] ?? ''
    const panel = css.match(/\.panel\s*\{([^}]*)\}/)?.[1] ?? ''
    // 卡片内边距收小
    expect(item).toMatch(/padding:\s*6px 8px/)
    expect(item).toContain('border-radius: var(--r-md)')
    // 面板内边距 + 列表内边距叠加后，卡片左/右/下都有留白
    expect(panel).toMatch(/padding:\s*10px/)
    expect(list).toMatch(/padding:\s*2px 6px 2px 3px/)
    // 卡片之间也有间距，不漏气
    expect(css.match(/\.listItems\s*\{([^}]*)\}/)?.[1]).toContain('gap: 6px')
  })

  it('列表项单行截断，完整原文通过 title 保留', () => {
    const item = css.match(/\.itemText\s*\{([^}]*)\}/)?.[1] ?? ''
    expect(item).toContain('text-overflow: ellipsis')
    expect(item).toContain('white-space: nowrap')
    expect(item).toContain('overflow: hidden')
    expect(component).toContain('title={marker.content}')
  })

  it('列表项语义由 li 承担，按钮保留原生角色', () => {
    const list = component.match(/<ul\b[^>]*>/)?.[0] ?? ''
    const item = component.match(/<li\b[^>]*>/)?.[0] ?? ''
    expect(list).toContain('className={styles.listItems}')
    expect(list).toContain('role="list"')
    expect(item).toContain('key={marker.id}')
    expect(item).toContain('className={styles.listItem}')
    expect(item).toContain('role="listitem"')
    expect(item).toContain('aria-posinset=')
    expect(item).toContain('aria-setsize=')
    // listitem 不再挂在 button 上，否则按钮角色被覆盖
    expect(component).not.toMatch(/<button[^>]*role="listitem"/)
    expect(css.match(/\.listItems\s*\{([^}]*)\}/)?.[1]).toContain('list-style: none')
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
