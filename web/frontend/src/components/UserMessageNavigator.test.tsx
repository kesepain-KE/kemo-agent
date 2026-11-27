import { createRef } from 'react'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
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

describe('UserMessageNavigator', () => {
  it('触发器展示当前轮次，展开后是搜索加用户消息列表的面板', () => {
    const onNavigate = vi.fn()
    const scrollRef = createRef<HTMLDivElement>()
    render(
      <div>
        <div ref={scrollRef}>
          <article data-user-message-id="message-1" />
          <article data-user-message-id="message-2" />
        </div>
        <UserMessageNavigator
          markers={markers}
          scrollContainerRef={scrollRef}
          integrationCount={10}
          onNavigate={onNavigate}
        />
      </div>,
    )

    const trigger = screen.getByRole('button', { name: '用户消息历史：共 10 轮' })
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByRole('searchbox')).not.toBeInTheDocument()

    fireEvent.click(trigger)
    expect(trigger).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByRole('searchbox', { name: '搜索本对话的用户消息' })).toBeInTheDocument()
    expect(screen.getByText('10 轮对话')).toBeInTheDocument()
    expect(screen.getByText('仅本对话的用户消息')).toBeInTheDocument()

    const list = within(screen.getByRole('list'))
    const items = list.getAllByRole('listitem')
    expect(items).toHaveLength(3)
    expect(items[0]).toHaveTextContent('第 4 轮')
    expect(items[0]).toHaveTextContent('第一条 请检查运行状态。')
    // 完整原文保留在 title，列表里只显示截断后的单行。
    expect(items[0]).toHaveAttribute('title', '# 第一条\n\n请检查运行状态。')
  })

  it('搜索只过滤本对话的用户消息，无匹配时给出空态', () => {
    render(
      <UserMessageNavigator markers={markers} scrollContainerRef={createRef<HTMLDivElement>()} onNavigate={vi.fn()} />,
    )
    fireEvent.click(screen.getByRole('button', { name: /用户消息历史/ }))
    const search = screen.getByRole('searchbox', { name: '搜索本对话的用户消息' })

    fireEvent.change(search, { target: { value: '第二条' } })
    expect(screen.getByText('匹配 1 条')).toBeInTheDocument()
    expect(within(screen.getByRole('list')).getAllByRole('listitem')).toHaveLength(1)

    fireEvent.change(search, { target: { value: '完全不存在的词' } })
    expect(screen.getByText('匹配 0 条')).toBeInTheDocument()
    expect(screen.getByText('没有匹配的用户消息')).toBeInTheDocument()

    // 清空后恢复完整列表
    fireEvent.change(search, { target: { value: '' } })
    expect(screen.getByText('6 轮对话')).toBeInTheDocument()
    expect(within(screen.getByRole('list')).getAllByRole('listitem')).toHaveLength(3)
  })

  it('点击列表项定位并关闭面板，清空搜索条件', () => {
    const onNavigate = vi.fn()
    render(
      <UserMessageNavigator markers={markers} scrollContainerRef={createRef<HTMLDivElement>()} onNavigate={onNavigate} />,
    )
    const trigger = screen.getByRole('button', { name: /用户消息历史/ })
    fireEvent.click(trigger)
    const search = screen.getByRole('searchbox', { name: '搜索本对话的用户消息' })
    fireEvent.change(search, { target: { value: '第二条' } })
    fireEvent.click(within(screen.getByRole('list')).getByRole('listitem'))

    expect(onNavigate).toHaveBeenCalledExactlyOnceWith('message-2')
    expect(trigger).toHaveAttribute('aria-expanded', 'false')

    // 重新打开时搜索条件已被清空
    fireEvent.click(trigger)
    expect(screen.getByRole('searchbox', { name: '搜索本对话的用户消息' })).toHaveValue('')
    expect(within(screen.getByRole('list')).getAllByRole('listitem')).toHaveLength(3)
  })

  it('长列表首屏只渲染一页，剩余条目通过继续显示或滚动加载', () => {
    render(
      <UserMessageNavigator
        markers={manyMarkers}
        scrollContainerRef={createRef<HTMLDivElement>()}
        onNavigate={vi.fn()}
      />,
    )
    fireEvent.click(screen.getByRole('button', { name: /用户消息历史/ }))
    const list = within(screen.getByRole('list'))
    expect(list.getAllByRole('listitem')).toHaveLength(60)
    expect(list.queryByText('消息 62', { exact: false })).not.toBeInTheDocument()

    const more = screen.getByRole('button', { name: /继续显示（还有 140 条）/ })
    fireEvent.click(more)
    expect(list.getAllByRole('listitem')).toHaveLength(120)

    // 列表滚动到底部时自动补一页
    const scrollable = screen.getByRole('list')
    Object.defineProperty(scrollable, 'scrollTop', { value: 9999, configurable: true })
    Object.defineProperty(scrollable, 'clientHeight', { value: 400, configurable: true })
    Object.defineProperty(scrollable, 'scrollHeight', { value: 10000, configurable: true })
    fireEvent.scroll(scrollable)
    expect(list.getAllByRole('listitem')).toHaveLength(180)
  })

  it('Escape 与点击外部都能关闭面板', () => {
    render(
      <UserMessageNavigator markers={markers} scrollContainerRef={createRef<HTMLDivElement>()} onNavigate={vi.fn()} />,
    )
    const trigger = screen.getByRole('button', { name: /用户消息历史/ })

    fireEvent.click(trigger)
    fireEvent.keyDown(screen.getByRole('dialog', { name: '用户消息历史' }), { key: 'Escape' })
    expect(trigger).toHaveAttribute('aria-expanded', 'false')

    fireEvent.click(trigger)
    fireEvent.pointerDown(document.body)
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
  })

  it('空会话隐藏，首条用户发言出现后即可展开并定位', () => {
    const onNavigate = vi.fn()
    const scrollRef = createRef<HTMLDivElement>()
    const { container, rerender } = render(
      <UserMessageNavigator markers={[]} scrollContainerRef={scrollRef} onNavigate={onNavigate} />,
    )
    expect(container).toBeEmptyDOMElement()

    rerender(
      <UserMessageNavigator markers={markers.slice(0, 1)} scrollContainerRef={scrollRef} onNavigate={onNavigate} />,
    )
    fireEvent.click(screen.getByRole('button', { name: '用户消息历史：共 4 轮' }))
    fireEvent.click(within(screen.getByRole('list')).getByRole('listitem'))
    expect(onNavigate).toHaveBeenCalledExactlyOnceWith('message-1')
    expect(compactUserMessagePreview('**标题**\n\n[链接](https://example.com) 后续内容', 8)).toBe('标题 链接 后续…')
  })

  it('滚动时更新触发器上的当前轮次进度', async () => {
    const scrollRef = createRef<HTMLDivElement>()
    const { container } = render(
      <div>
        <div ref={scrollRef} className="scroll-host">
          <article data-user-message-id="message-1" />
          <article data-user-message-id="message-2" />
        </div>
        <UserMessageNavigator
          markers={markers}
          scrollContainerRef={scrollRef}
          integrationCount={6}
          onNavigate={vi.fn()}
        />
      </div>,
    )
    const scrollable = container.querySelector('.scroll-host') as HTMLElement
    Object.defineProperty(scrollable, 'clientHeight', { value: 100, configurable: true })
    Object.defineProperty(scrollable, 'scrollTop', { value: 0, configurable: true })
    Object.defineProperty(scrollable, 'scrollHeight', { value: 400, configurable: true })
    const rect = (top: number) => ({ top, height: 40, bottom: top + 40 }) as DOMRect
    const first = container.querySelector('[data-user-message-id="message-1"]') as HTMLElement
    const second = container.querySelector('[data-user-message-id="message-2"]') as HTMLElement
    first.getBoundingClientRect = () => rect(0)
    second.getBoundingClientRect = () => rect(200)
    scrollable.getBoundingClientRect = () => rect(0)

    fireEvent.scroll(scrollable)
    await waitFor(() => expect(
      screen.getByRole('progressbar', { name: '当前轮次位置' }),
    ).toHaveAttribute('aria-valuenow', '4'))

    // 视口中心移到第二条附近时，当前轮次跟随更新
    first.getBoundingClientRect = () => rect(-160)
    second.getBoundingClientRect = () => rect(40)
    fireEvent.scroll(scrollable)
    await waitFor(() => expect(
      screen.getByRole('progressbar', { name: '当前轮次位置' }),
    ).toHaveAttribute('aria-valuenow', '5'))
  })
})
