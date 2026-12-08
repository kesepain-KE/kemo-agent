import { act, fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { GuidanceMessage } from '../pages/chatPresentation'
import * as clipboard from '../utils/clipboard'
import { ReasoningTrace, ToolCallCard, toolArgumentSummary, UsageCard } from './RunEventCards'

describe('RunEventCards', () => {
  it('延迟引导排队时显示等待工具，不显示已应用', () => {
    const item = { id: 'g1', kind: 'guidance', mode: 'background', content: '处理完再调整' } as const
    const { rerender } = render(<GuidanceMessage user="alice" item={{ ...item, status: 'submitting' }} placement="current" />)
    expect(screen.queryByText('已排队，等当前工具完成后引导')).not.toBeInTheDocument()
    rerender(<GuidanceMessage user="alice" item={{ ...item, status: 'queued' }} placement="current" />)
    expect(screen.getByText('已排队，等当前工具完成后引导')).toBeInTheDocument()
    expect(screen.getByRole('article')).toHaveAttribute('data-guidance-status', 'queued')
    expect(screen.queryByText('引导成功')).not.toBeInTheDocument()
    rerender(<GuidanceMessage user="alice" item={{ ...item, status: 'completed' }} placement="completed" />)
    expect(screen.getByText('引导成功')).toBeInTheDocument()
    expect(screen.queryByText('已排队，等当前工具完成后引导')).not.toBeInTheDocument()
  })

  it('运行中默认展开、尊重手动折叠，并在运行结束后自动收起', () => {
    const { rerender } = render(<ReasoningTrace item={{ id: 'r1', kind: 'reasoning', content: '正在分析', streaming: true }} />)
    const toggle = screen.getByRole('button', { name: '正在思考' })
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    fireEvent.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'false')

    rerender(<ReasoningTrace item={{ id: 'r1', kind: 'reasoning', content: '继续分析', streaming: true }} />)
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'true')

    rerender(<ReasoningTrace item={{ id: 'r1', kind: 'reasoning', content: '分析完成', streaming: false }} />)
    expect(screen.getByRole('button', { name: '思考过程' })).toHaveAttribute('aria-expanded', 'false')
  })

  it('思考复制按钮位于正文末尾的操作区', () => {
    render(<ReasoningTrace item={{ id: 'r1', kind: 'reasoning', content: '正在分析', streaming: true }} />)
    expect(screen.getByRole('button', { name: '复制思考过程' }).closest('.trace-body-actions')).not.toBeNull()
  })

  it('思考增量同帧显示，保留纯文本、换行和复制；折叠时清理、展开不补播', async () => {
    const copy = vi.spyOn(clipboard, 'copyText').mockResolvedValue()
    const show = (content: string, streaming = true) => <ReasoningTrace reveal
      item={{ id: 'r1', kind: 'reasoning', content, streaming }} />
    try {
      const { container, rerender } = render(show('先想'))
      const pre = container.querySelector('pre')!
      const units = () => [...pre.querySelectorAll('.stream-text-reveal')]
      const first = units()[0]
      rerender(show('先想清楚'))
      expect(units()[0]).toBe(first)
      expect(pre.textContent).toBe('先想清楚')

      const content = '先想清楚\n  **原样保留**：English text 👨‍👩‍👧‍👦'
      rerender(show(content))
      expect(units().map(node => node.textContent)).toContain('👨‍👩‍👧‍👦')
      expect(pre.textContent).toBe(content)
      expect(pre.querySelector('strong')).toBeNull()
      await act(async () => fireEvent.click(screen.getByRole('button', { name: '复制思考过程' })))
      expect(copy).toHaveBeenCalledWith(content)

      const toggle = screen.getByRole('button', { name: '正在思考' })
      fireEvent.click(toggle)
      rerender(show(content + '\n折叠时收到'))
      expect(units()).toHaveLength(0)
      fireEvent.click(toggle)
      expect(pre.textContent).toBe(content + '\n折叠时收到')
      expect(units()).toHaveLength(0)
      const all = content + '\n折叠时收到\n新的字'
      rerender(show(all))
      expect(units().map(node => node.textContent).join('')).toBe('新的字')
      rerender(show(all, false))
      expect(pre.textContent).toBe(all)
      expect(units()).toHaveLength(0)
      expect(toggle).toHaveAttribute('aria-expanded', 'false')
    } finally { copy.mockRestore() }
  })

  it('减少动态效果时立即显示思考文本，调回后只渐显新字', () => {
    let reduced = true
    const media = Object.defineProperty(new EventTarget(), 'matches', { get: () => reduced })
    vi.stubGlobal('matchMedia', () => media)
    const show = (content: string) => <ReasoningTrace reveal
      item={{ id: 'r1', kind: 'reasoning', content, streaming: true }} />
    try {
      const { container, rerender } = render(show('立即出现'))
      const pre = container.querySelector('pre')!
      expect(pre.textContent).toBe('立即出现')
      expect(pre.querySelector('.stream-text-reveal')).toBeNull()
      act(() => { reduced = false; media.dispatchEvent(new Event('change')) })
      rerender(show('立即出现后续文字'))
      expect(Array.from(pre.querySelectorAll('.stream-text-reveal'), node => node.textContent).join('')).toBe('后续文字')
      act(() => { reduced = true; media.dispatchEvent(new Event('change')) })
      expect(pre.textContent).toBe('立即出现后续文字')
      expect(pre.querySelector('.stream-text-reveal')).toBeNull()
    } finally { vi.unstubAllGlobals() }
  })

  it('隐藏标签页时结束动效，回来后只对新内容播放', () => {
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
    const show = (content: string) => <ReasoningTrace reveal
      item={{ id: 'r1', kind: 'reasoning', content, streaming: true }} />
    try {
      const { container, rerender } = render(show('第一段'))
      const pre = container.querySelector('pre')!
      expect(pre.querySelector('.stream-text-reveal')).not.toBeNull()
      hidden.mockReturnValue(true)
      fireEvent(document, new Event('visibilitychange'))
      rerender(show('第一段后台收到'))
      expect(pre.textContent).toBe('第一段后台收到')
      expect(pre.querySelector('.stream-text-reveal')).toBeNull()
      hidden.mockReturnValue(false)
      fireEvent(document, new Event('visibilitychange'))
      expect(pre.querySelector('.stream-text-reveal')).toBeNull()
      rerender(show('第一段后台收到新的文字'))
      expect([...pre.querySelectorAll('.stream-text-reveal')].map(node => node.textContent).join('')).toBe('新的文字')
    } finally { hidden.mockRestore() }
  })

  it('两张实时思考卡各自确定新增范围，替换一张不影响另一张', () => {
    const show = (text: string) => <>
      <ReasoningTrace reveal item={{ id: 'a', kind: 'reasoning', content: text, streaming: true }} />
      <ReasoningTrace reveal item={{ id: 'b', kind: 'reasoning', content: '另一张卡', streaming: true }} />
    </>
    const { container, rerender } = render(show('旧思考'))
    const [first, second] = container.querySelectorAll('pre')
    const live = second.querySelector('.stream-text-reveal')
    expect(live).not.toBeNull()
    rerender(show('替换后的思考'))
    expect(first.textContent).toBe('替换后的思考')
    expect(first.querySelector('.stream-text-reveal')).toBeNull()
    expect(second.querySelector('.stream-text-reveal')).toBe(live)
    rerender(show('替换后的思考继续'))
    expect([...first.querySelectorAll('.stream-text-reveal')].map(node => node.textContent).join('')).toBe('继续')
    expect(second.querySelector('.stream-text-reveal')).toBe(live)
  })

  it('手动上滚读思考时不去追新内容，也不在回到底部补播', () => {
    const show = (content: string) => <ReasoningTrace reveal
      item={{ id: 'r1', kind: 'reasoning', content, streaming: true }} />
    const { container, rerender } = render(show('已有思考'))
    const body = container.querySelector<HTMLElement>('.trace-body')!
    vi.spyOn(body, 'scrollHeight', 'get').mockReturnValue(600)
    vi.spyOn(body, 'clientHeight', 'get').mockReturnValue(300)
    body.scrollTop = 0
    fireEvent.scroll(body)
    rerender(show('已有思考不影响正在查看的内容'))
    expect(body.scrollTop).toBe(0)
    expect(body.querySelector('pre')?.textContent).toBe('已有思考不影响正在查看的内容')
    expect(body.querySelector('.stream-text-reveal')).toBeNull()
    body.scrollTop = 300
    fireEvent.scroll(body)
    expect(body.querySelector('.stream-text-reveal')).toBeNull()
    rerender(show('已有思考不影响正在查看的内容新字'))
    expect([...body.querySelectorAll('.stream-text-reveal')].map(node => node.textContent).join('')).toBe('新字')
  })

  it('工具调用即使运行中也默认折叠', () => {
    render(<ToolCallCard item={{ id: 't1', kind: 'tool', callId: 'call-1', name: 'file', status: 'running' }} />)
    expect(screen.getByRole('button', { name: /file/ })).toHaveAttribute('aria-expanded', 'false')
  })

  it('折叠工具卡隐藏机器调用 ID 并显示脱敏后的横向参数摘要', () => {
    const { container } = render(<ToolCallCard item={{
      id: 't1', kind: 'tool', callId: 'call_02_machine_id', name: 'memory_manage', status: 'success',
      arguments: { action: 'delete', tier: 'seven_days', filename: 'device.md', access_token: 'secret-value' },
    }} />)
    const summary = container.querySelector('.tool-call-summary')
    expect(screen.queryByText('call_02_machine_id')).not.toBeInTheDocument()
    expect(summary).toHaveTextContent('action: delete · tier: seven_days · filename: device.md · access_token: ••••')
    expect(summary).toHaveAttribute('title', 'action: delete · tier: seven_days · filename: device.md · access_token: ••••')
  })

  it('历史工具参数也能生成无需展开即可查看的摘要', () => {
    expect(toolArgumentSummary('{"command":"Get-ChildItem users/kesepain","timeout":30}', undefined))
      .toBe('command: Get-ChildItem users/kesepain · timeout: 30')
  })

  it('工具运行时从零计时，完成后锁定耗时并显示结果', () => {
    vi.useFakeTimers()
    try {
      const { container, rerender } = render(<ToolCallCard item={{
        id: 't1', kind: 'tool', callId: 'call-1', name: 'shell', arguments: { command: 'status' }, status: 'running',
      }} />)
      const arc = container.querySelector('.tool-call-status .ki-spin-arc')
      expect(arc).toBeInTheDocument()
      expect(container.querySelector('.tool-elapsed')).toHaveTextContent('0.0 s')
      act(() => vi.advanceTimersByTime(1000))
      expect(container.querySelector('.tool-elapsed')).toHaveTextContent('1.0 s')
      expect(container.querySelector('.tool-call-status .ki-spin-arc')).toBe(arc)
      act(() => vi.advanceTimersByTime(250))
      expect(container.querySelector('.tool-elapsed')).toHaveTextContent('1.3 s')
      expect(container.querySelector('.tool-call-status .ki-spin-arc')).toBe(arc)

      fireEvent.click(screen.getByRole('button', { name: /shell/ }))
      expect(screen.getByText('工具仍在运行，完成后显示结果')).toBeInTheDocument()
      expect(container.querySelectorAll('svg.tool-running-spinner')).toHaveLength(2)
      expect(container.querySelector('.tool-call-status.success')).toBeNull()

      rerender(<ToolCallCard item={{
        id: 't1', kind: 'tool', callId: 'call-1', name: 'shell', arguments: { command: 'status' },
        result: { ok: true }, status: 'success', elapsedMs: 1234,
      }} />)
      expect(container.querySelector('.tool-elapsed')).toHaveTextContent('1.2 s')
      expect(screen.queryByText('工具仍在运行，完成后显示结果')).not.toBeInTheDocument()
      expect(screen.getByText(/"ok": true/)).toBeInTheDocument()
      expect(container.querySelector('.tool-call-status.success')).toHaveAttribute('aria-label', '已完成')
      expect(container.querySelector('.tool-call-status.success')).not.toHaveTextContent('已完成')
      expect(container.querySelector('.ki-spin-arc')).toBeNull()
      expect(container.querySelector('.tool-call-meta')?.lastElementChild).toHaveClass('tool-call-status', 'success')
    } finally {
      vi.useRealTimers()
    }
  })

  it('工具正文点击后才渲染，并完整显示当前可用的参数和结果', () => {
    const longText = 'x'.repeat(5100)
    const { container } = render(<ToolCallCard item={{
      id: 't1', kind: 'tool', callId: 'call-1', name: 'shell', status: 'success',
      argumentsText: longText, resultText: longText,
    }} />)
    expect(container.querySelector('.tool-call-body')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: /shell/ }))
    const payloads = [...container.querySelectorAll('.tool-call-panel pre')].map((node) => node.textContent || '')
    expect(payloads).toHaveLength(2)
    expect(payloads.every((text) => text === longText)).toBe(true)

    const body = container.querySelector('.tool-call-body')
    fireEvent.click(screen.getByRole('button', { name: /shell/ }))
    expect(container.querySelector('.tool-call-collapse')).toHaveAttribute('aria-hidden', 'true')
    fireEvent.click(screen.getByRole('button', { name: /shell/ }))
    expect(container.querySelector('.tool-call-body')).toBe(body)
  })

  it('超时时未确认退出使用独立状态、固定已知耗时并显示回执', () => {
    vi.useFakeTimers()
    try {
      const { container } = render(<ToolCallCard item={{
        id: 't1', kind: 'tool', callId: 'call-1', name: 'file', status: 'still_running',
        elapsedMs: 300000, result: { ok: false, error: { still_running: true } },
      }} />)
      expect(container.querySelector('.tool-call-status.still_running')).toHaveAttribute('aria-label', '超时后未确认退出')
      expect(container.querySelector('.tool-call-status.still_running svg')).not.toBeNull()
      expect(container.querySelector('.tool-call-status.error')).toBeNull()
      expect(container.querySelector('.tool-running-spinner')).toBeNull()
      act(() => vi.advanceTimersByTime(2000))
      expect(container.querySelector('.tool-elapsed')).toHaveTextContent('5.0 min')
      fireEvent.click(screen.getByRole('button', { name: /file/ }))
      expect(screen.getByText(/"still_running": true/)).toBeInTheDocument()
      expect(screen.getByText(/执行结果尚未确认，请先核对状态/)).toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

  it('展开工具卡时会格式化紧凑 JSON，并展开嵌套 JSON 字符串', () => {
    const { container } = render(<ToolCallCard item={{
      id: 't1', kind: 'tool', callId: 'call-1', name: 'shell', status: 'success',
      argumentsText: '{"command":"Get-ChildItem","options":{"depth":2}}',
      resultText: '{"content":"{\\"status\\":\\"ok\\",\\"lines\\":[\\"first\\\\nsecond\\"]}"}',
    }} />)

    fireEvent.click(screen.getByRole('button', { name: /shell/ }))
    const payloads = [...container.querySelectorAll('.tool-call-panel pre')].map((node) => node.textContent || '')
    expect(payloads[0]).toContain('"options": {\n')
    expect(payloads[0]).toContain('\n  "command": "Get-ChildItem"')
    expect(payloads[1]).toContain('"content": {\n')
    expect(payloads[1]).toContain('"lines": [\n')
    expect(payloads[1]).toContain('"first\n')
    expect(payloads[1]).toContain('second"')
  })

  it('运行统计是没有下拉按钮的静态指标面板', () => {
    render(<UsageCard item={{
      id: 'u1', kind: 'usage', elapsedMs: 2200, providerRequestCount: 2,
      usage: { prompt_tokens: 11838, completion_tokens: 27, total_tokens: 11865, cached_prompt_tokens: 7296, cache_hit_rate: .616 },
    }} />)
    expect(screen.getByRole('group', { name: '本轮运行统计' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /运行统计/ })).not.toBeInTheDocument()
    expect(screen.getByText('7,296')).toBeInTheDocument()
    expect(screen.getByText('61.6%')).toBeInTheDocument()
    expect(screen.getByText('请求')).toBeInTheDocument()
    expect(screen.getByText('2')).toBeInTheDocument()
    expect(screen.getByText('2.2 s')).toBeInTheDocument()
  })

  it('缓存统计区分未知值和明确的零', () => {
    const { rerender } = render(<UsageCard item={{
      id: 'unknown', kind: 'usage', usage: {
        prompt_tokens: 8, completion_tokens: 1, cached_prompt_tokens: null, cache_hit_rate: null,
      },
    }} />)
    expect(screen.getAllByText('—')).toHaveLength(3)

    rerender(<UsageCard item={{
      id: 'zero', kind: 'usage', usage: {
        prompt_tokens: 8, completion_tokens: 1, cached_prompt_tokens: 0, cache_hit_rate: 0,
      },
    }} />)
    expect(screen.getByText('0.0%')).toBeInTheDocument()
    expect(screen.getByText('0')).toBeInTheDocument()
  })
})
