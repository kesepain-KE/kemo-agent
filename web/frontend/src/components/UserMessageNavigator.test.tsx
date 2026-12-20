import { createRef } from 'react'
import { act, createEvent, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { compactUserMessagePreview, UserMessageNavigator, type UserMessageMarker } from './UserMessageNavigator'

const markers: UserMessageMarker[] = [
  { id: 'message-1', content: '# 第一条\n\n请检查运行状态。', integration_number: 4 },
  { id: 'message-2', content: '第二条用户消息', integration_number: 5 },
  { id: 'message-3', content: '第三条用户消息', integration_number: 6 },
]
const manyMarkers: UserMessageMarker[] = Array.from({ length: 200 }, (_, index) => ({
  id: `message-${index + 1}`,
  content: `消息 ${index + 1}`,
  integration_number: index + 1,
}))

const renderNavigator = (props: Partial<Parameters<typeof UserMessageNavigator>[0]> = {}) => render(
  <UserMessageNavigator
    markers={markers}
    scrollContainerRef={createRef<HTMLDivElement>()}
    onNavigate={vi.fn()}
    {...props}
  />,
)

// 列表项本身是 li，按钮在内部；点击要用按钮。
const itemButtons = () => within(screen.getByRole('list')).getAllByRole('button')

describe('UserMessageNavigator', () => {
  it('面板收起时胶囊仍显示轨道、指示头和当前轮次', () => {
    renderNavigator({ integrationCount: 10 })
    const hotspot = screen.getByRole('button', { name: '用户消息历史' })
    expect(hotspot).toHaveAttribute('aria-expanded', 'false')
    const progress = within(hotspot).getByRole('progressbar', { name: '当前轮次位置' })
    const label = within(hotspot).getByText('6')
    expect(progress).toHaveAttribute('aria-valuemin', '1')
    expect(progress).toHaveAttribute('aria-valuemax', '10')
    expect(progress).toHaveAttribute('aria-valuenow', '6')
    expect(progress.querySelector('.user-message-progress-thumb')).toBeInTheDocument()
    expect(progress.nextElementSibling).toBe(label)
    expect(label).toBeVisible()
    expect(screen.getByRole('status')).toHaveTextContent('当前第 6 轮，共 10 轮')
    expect(screen.queryByRole('searchbox')).not.toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('指针移入即闪现面板，移出后消失', () => {
    vi.useFakeTimers()
    try {
      renderNavigator()
      const hotspot = screen.getByRole('button', { name: '用户消息历史' })

      fireEvent.pointerEnter(hotspot)
      expect(screen.getByRole('dialog', { name: '用户消息历史' })).toBeInTheDocument()
      expect(hotspot).toHaveAttribute('aria-expanded', 'true')

      fireEvent.pointerLeave(hotspot)
      expect(screen.getByRole('dialog', { name: '用户消息历史' })).toBeInTheDocument()
      act(() => { vi.advanceTimersByTime(200) })
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

  it('从热区移到面板内部不会关闭，离开面板才消失', () => {
    vi.useFakeTimers()
    try {
      renderNavigator()
      const hotspot = screen.getByRole('button', { name: '用户消息历史' })
      fireEvent.pointerEnter(hotspot)
      const panel = screen.getByRole('dialog', { name: '用户消息历史' })

      fireEvent.pointerLeave(hotspot)
      fireEvent.pointerEnter(panel)
      act(() => { vi.advanceTimersByTime(200) })
      expect(screen.getByRole('dialog', { name: '用户消息历史' })).toBeInTheDocument()

      fireEvent.pointerLeave(panel)
      act(() => { vi.advanceTimersByTime(200) })
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

  it('触屏不走悬停，点击胶囊打开、点击外部关闭', () => {
    vi.useFakeTimers()
    try {
      renderNavigator()
      const hotspot = screen.getByRole('button', { name: '用户消息历史' })

      // jsdom 没有 PointerEvent，fireEvent 传参不会挂上 pointerType；
      // 这里显式构造带 pointerType 的事件，才真正走触屏分支。
      const withPointerType = <T extends Event>(event: T, pointerType: string): T => {
        Object.defineProperty(event, 'pointerType', { value: pointerType })
        return event
      }
      fireEvent(hotspot, withPointerType(createEvent.pointerOver(hotspot), 'touch'))
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()

      // 触屏通过点击打开，且抬手产生的离开不会关闭面板
      fireEvent.click(hotspot)
      expect(screen.getByRole('dialog', { name: '用户消息历史' })).toBeInTheDocument()
      fireEvent(hotspot, withPointerType(createEvent.pointerOut(hotspot), 'touch'))
      act(() => { vi.advanceTimersByTime(200) })
      expect(screen.getByRole('dialog', { name: '用户消息历史' })).toBeInTheDocument()

      fireEvent.pointerDown(document.body)
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

  it('面板含搜索框与用户消息列表，卡片单行截断并保留完整原文', () => {
    renderNavigator({ integrationCount: 10 })
    fireEvent.pointerEnter(screen.getByRole('button', { name: '用户消息历史' }))

    expect(screen.getByRole('searchbox', { name: '搜索本对话的用户消息' })).toBeInTheDocument()
    expect(screen.getByText('10 轮对话')).toBeInTheDocument()
    expect(screen.getByText('仅本对话的用户消息')).toBeInTheDocument()

    const items = within(screen.getByRole('list')).getAllByRole('listitem')
    expect(items).toHaveLength(3)
    const first = within(items[0]).getByRole('button')
    expect(first).toHaveTextContent('第 4 轮')
    expect(first).toHaveTextContent('第一条 请检查运行状态。')
    expect(first).toHaveAttribute('title', '# 第一条\n\n请检查运行状态。')
  })

  it('搜索只过滤本对话的用户消息，无匹配时给出空态', () => {
    renderNavigator()
    fireEvent.pointerEnter(screen.getByRole('button', { name: '用户消息历史' }))
    const search = screen.getByRole('searchbox', { name: '搜索本对话的用户消息' })

    fireEvent.change(search, { target: { value: '第二条' } })
    expect(screen.getByText('匹配 1 条')).toBeInTheDocument()
    expect(itemButtons()).toHaveLength(1)

    fireEvent.change(search, { target: { value: '完全不存在的词' } })
    expect(screen.getByText('匹配 0 条')).toBeInTheDocument()
    expect(screen.getByText('没有匹配的用户消息')).toBeInTheDocument()

    fireEvent.change(search, { target: { value: '' } })
    expect(screen.getByText('6 轮对话')).toBeInTheDocument()
    expect(itemButtons()).toHaveLength(3)
  })

  it('搜索结果变空后面板仍然打开，不因高度变化被判为离开', () => {
    renderNavigator()
    fireEvent.pointerEnter(screen.getByRole('button', { name: '用户消息历史' }))
    const search = screen.getByRole('searchbox', { name: '搜索本对话的用户消息' })
    fireEvent.change(search, { target: { value: '完全不存在的词' } })
    // 面板高度固定，搜索框与结果区位置不变；这里验证它没有被关掉
    expect(screen.getByRole('dialog', { name: '用户消息历史' })).toBeInTheDocument()
    expect(screen.getByRole('searchbox', { name: '搜索本对话的用户消息' })).toHaveValue('完全不存在的词')
  })

  it('点击列表项定位并关闭面板，搜索条件被清空', () => {
    const onNavigate = vi.fn()
    renderNavigator({ onNavigate })
    const hotspot = screen.getByRole('button', { name: '用户消息历史' })
    fireEvent.pointerEnter(hotspot)
    fireEvent.change(screen.getByRole('searchbox', { name: '搜索本对话的用户消息' }), {
      target: { value: '第二条' },
    })
    fireEvent.click(itemButtons()[0])

    expect(onNavigate).toHaveBeenCalledExactlyOnceWith(markers[1])
    expect(hotspot).toHaveAttribute('aria-expanded', 'false')

    fireEvent.pointerEnter(hotspot)
    expect(screen.getByRole('searchbox', { name: '搜索本对话的用户消息' })).toHaveValue('')
    expect(itemButtons()).toHaveLength(3)
  })

  it('虚拟列表正反向滚动与跨窗口搜索均只挂载一页', async () => {
    const scrollRef = createRef<HTMLDivElement>()
    render(
      <>
        <div ref={scrollRef}><article data-user-message-id="message-1" /></div>
        <UserMessageNavigator markers={manyMarkers} scrollContainerRef={scrollRef} onNavigate={vi.fn()} />
      </>,
    )
    await waitFor(() => expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '1'))
    fireEvent.pointerEnter(screen.getByRole('button', { name: '用户消息历史' }))
    expect(within(screen.getByRole('list')).getAllByRole('listitem')).toHaveLength(60)

    const scrollable = screen.getByRole('list').parentElement!
    Object.defineProperty(scrollable, 'clientHeight', { value: 400, configurable: true })
    for (const top of [5200, 9999, 0]) {
      scrollable.scrollTop = top
      fireEvent.scroll(scrollable)
      expect(itemButtons()).toHaveLength(60)
      expect(itemButtons()[0].parentElement).toHaveAttribute('aria-setsize', '200')
      expect(itemButtons()[0].parentElement).toHaveAttribute('aria-posinset', top === 0 ? '1' : top === 5200 ? '81' : '141')
    }
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: '消息 199' } })
    expect(itemButtons()).toHaveLength(1)
    expect(itemButtons()[0]).toHaveTextContent('第 199 轮')
  })

  it('展开时定位到第 200 轮，保持正序且不覆盖手动滚动', () => {
    const scrollRef = createRef<HTMLDivElement>()
    const onNavigate = vi.fn()
    const view = (navigating: boolean) => (
      <UserMessageNavigator markers={manyMarkers} scrollContainerRef={scrollRef}
        onNavigate={onNavigate} navigating={navigating} />
    )
    const originalBounds = HTMLElement.prototype.getBoundingClientRect
    const bounds = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      return this.title === '消息 200'
        ? { top: 800, height: 40 } as DOMRect
        : originalBounds.call(this)
    })
    try {
      const { rerender } = render(view(false))
      fireEvent.pointerEnter(screen.getByRole('button', { name: '用户消息历史' }))
      const list = screen.getByRole('list').parentElement!
      const buttons = itemButtons()
      expect(buttons).toHaveLength(60)
      expect(buttons[0]).toHaveTextContent('第 141 轮')
      expect(buttons.at(-1)).toHaveTextContent('第 200 轮')
      expect(buttons.at(-1)).toHaveAttribute('aria-current', 'true')
      expect(list.scrollTop).toBeGreaterThan(0)

      list.scrollTop = 100
      fireEvent.scroll(list)
      rerender(view(true))
      expect(list.scrollTop).toBe(100)
    } finally {
      bounds.mockRestore()
    }
  })

  it('焦点不在面板内时按 Escape 也能关闭', () => {
    renderNavigator()
    const hotspot = screen.getByRole('button', { name: '用户消息历史' })
    fireEvent.pointerEnter(hotspot)
    expect(screen.getByRole('dialog', { name: '用户消息历史' })).toBeInTheDocument()
    // 焦点留在文档层，靠 document 上的监听兜住
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(hotspot).toHaveAttribute('aria-expanded', 'false')
  })

  it('空会话隐藏，首条用户发言出现后热区才出现并可定位', () => {
    const onNavigate = vi.fn()
    const scrollRef = createRef<HTMLDivElement>()
    const { container, rerender } = render(
      <UserMessageNavigator markers={[]} scrollContainerRef={scrollRef} onNavigate={onNavigate} />,
    )
    expect(container).toBeEmptyDOMElement()

    rerender(
      <UserMessageNavigator markers={markers.slice(0, 1)} scrollContainerRef={scrollRef} onNavigate={onNavigate} />,
    )
    fireEvent.pointerEnter(screen.getByRole('button', { name: '用户消息历史' }))
    fireEvent.click(itemButtons()[0])
    expect(onNavigate).toHaveBeenCalledExactlyOnceWith(markers[0])
    expect(compactUserMessagePreview('**标题**\n\n[链接](https://example.com) 后续内容', 8)).toBe('标题 链接 后续…')
  })

  it('列表项承担 listitem 语义，内部保留原生按钮', () => {
    renderNavigator()
    fireEvent.pointerEnter(screen.getByRole('button', { name: '用户消息历史' }))
    const list = screen.getByRole('list')
    expect(list.tagName).toBe('UL')
    const items = within(list).getAllByRole('listitem')
    for (const item of items) {
      expect(item.tagName).toBe('LI')
      // 按钮仍可被键盘聚焦，语义没被 role 覆盖
      expect(within(item).getByRole('button')).toBeInTheDocument()
    }
  })

  it('滚动时胶囊指示头、数字和高亮跟随视口中心的用户发言', async () => {
    const scrollRef = createRef<HTMLDivElement>()
    const { container } = render(
      <div>
        <div ref={scrollRef} className="scroll-host">
          <article data-user-message-id="message-1" />
          <article data-user-message-id="message-2" />
        </div>
        <UserMessageNavigator
          markers={markers.slice(0, 2)}
          scrollContainerRef={scrollRef}
          integrationCount={5}
          onNavigate={vi.fn()}
        />
      </div>,
    )
    const scrollable = container.querySelector('.scroll-host') as HTMLElement
    Object.defineProperty(scrollable, 'clientHeight', { value: 100, configurable: true })
    const rect = (top: number) => ({ top, height: 40, bottom: top + 40 }) as DOMRect
    const first = container.querySelector('[data-user-message-id="message-1"]') as HTMLElement
    const second = container.querySelector('[data-user-message-id="message-2"]') as HTMLElement
    scrollable.getBoundingClientRect = () => rect(0)
    first.getBoundingClientRect = () => rect(30)
    second.getBoundingClientRect = () => rect(300)

    const hotspot = screen.getByRole('button', { name: '用户消息历史' })
    const progress = within(hotspot).getByRole('progressbar', { name: '当前轮次位置' })
    // 首次挂载即算一次，第一条最靠近视口中心
    await waitFor(() => expect(within(hotspot).getByText('4')).toBeVisible())
    expect(progress.style.getPropertyValue('--round-progress')).toBe('75%')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    fireEvent.pointerEnter(hotspot)
    const [firstButton, secondButton] = itemButtons()
    expect(firstButton).toHaveAttribute('aria-current', 'true')
    const list = screen.getByRole('list').parentElement!
    secondButton.getBoundingClientRect = () => rect(380)

    // 视口中心移到第二条附近后，高亮切换
    first.getBoundingClientRect = () => rect(-200)
    second.getBoundingClientRect = () => rect(40)
    fireEvent.scroll(scrollable)
    await waitFor(() => expect(secondButton).toHaveAttribute('aria-current', 'true'))
    expect(list.scrollTop).toBeGreaterThan(0)
    expect(scrollable.scrollTop).toBe(0)
    expect(within(hotspot).getByText('5')).toBeVisible()
    expect(progress.style.getPropertyValue('--round-progress')).toBe('100%')
  })
})
