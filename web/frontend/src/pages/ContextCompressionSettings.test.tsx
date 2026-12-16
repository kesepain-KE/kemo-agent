import { fireEvent, render, screen, within } from '@testing-library/react'
import { useState } from 'react'
import { describe, expect, it } from 'vitest'
import type { OverviewResponse } from '../types/api'
import { ContextCompressionSettings } from './ContextCompressionSettings'
import { buildGlobalDraft } from './settingsSupport'

const saved = buildGlobalDraft({ agents: { max_active_context_tokens: 0 } }).agents
const snapshot: OverviewResponse['context_snapshot'] = {
  available: true, source: 'cardstream', measurement: 'local_estimate', captured_at: '',
  system_prompt_tokens: 1000, tool_schema_tokens: 0, conversation_tokens: 0, summary_tokens: 0,
  other_tokens: 0, total_tokens: 1000, capacity_tokens: 600000, cards_active: 0, percent: 0.17,
  context_policy: { mode: 'fixed_ratio', scope: 'default' }, compression_threshold: 480000,
}

describe('context compression settings', () => {
  it('keeps three modes in the same control and only edits a retained manual value in soft-limit mode', () => {
    function Settings() {
      const [draft, setDraft] = useState(saved)
      return <ContextCompressionSettings draft={draft} saved={saved} snapshot={snapshot}
        runId="" running={false} language="zh-CN" onChange={setDraft} />
    }

    render(<Settings />)
    const group = within(screen.getByRole('radiogroup', { name: '压缩模式' }))
    expect(group.getAllByRole('radio').map(radio => radio.textContent || radio.parentElement?.textContent))
      .toEqual(['固定比例', '手动软上限', '自动阈值'])
    expect(group.getByRole('radio', { name: '固定比例' })).toBeChecked()
    expect(screen.getByRole('status')).toHaveTextContent('固定比例480,000 Token')
    expect(screen.queryByRole('spinbutton')).not.toBeInTheDocument()
    fireEvent.click(group.getByRole('radio', { name: '手动软上限' }))
    const limit = screen.getByRole('spinbutton', { name: '活跃上下文软上限' })
    expect(limit).toHaveValue(384000)
    fireEvent.change(limit, { target: { value: '350000' } })
    fireEvent.click(group.getByRole('radio', { name: '自动阈值' }))
    expect(group.getByRole('radio', { name: '自动阈值' })).toBeChecked()
    expect(screen.getByText('128K–864K Token')).toBeInTheDocument()
    expect(screen.queryByRole('spinbutton')).not.toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('固定比例480,000 Token')
    fireEvent.click(group.getByRole('radio', { name: '手动软上限' }))
    expect(screen.getByRole('spinbutton')).toHaveValue(350000)
  })

  it('displays the current run rather than a newly saved default, and ignores snapshots from another run', () => {
    const runningSnapshot: typeof snapshot = {
      ...snapshot, compression_threshold: 512000,
      context_policy: { mode: 'auto', scope: 'run', run_id: 'r1' },
    }
    const props = { draft: saved, saved, runId: 'r1', running: true, language: 'zh-CN' as const, onChange: () => {} }
    const { rerender } = render(<ContextCompressionSettings {...props} snapshot={runningSnapshot} />)
    expect(screen.getByRole('status')).toHaveTextContent('自动阈值512,000 Token')
    expect(screen.getByRole('radio', { name: '固定比例' })).toBeChecked()
    rerender(<ContextCompressionSettings {...props} snapshot={{ ...runningSnapshot, compression_threshold: null }} />)
    expect(screen.getByRole('status')).toHaveTextContent('软压缩暂缓')
    rerender(<ContextCompressionSettings {...props} runId="r2" snapshot={runningSnapshot} />)
    expect(screen.getByRole('status')).toHaveTextContent('—')
    rerender(<ContextCompressionSettings {...props} runId="" running={false} snapshot={{
      ...snapshot, compression_threshold: 512000, context_policy: { mode: 'auto', scope: 'session' },
    }} />)
    expect(screen.getByRole('status')).toHaveTextContent('自动阈值512,000 Token')
    rerender(<ContextCompressionSettings {...props} runId="" running={false} snapshot={snapshot} />)
    expect(screen.getByRole('status')).toHaveTextContent('固定比例480,000 Token')
  })
})
