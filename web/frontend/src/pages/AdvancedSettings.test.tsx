import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { AdvancedSettings } from './AdvancedSettings'

describe('AdvancedSettings', () => {
  it('敏感信息检查默认关闭，只提交用户主动修改的全局开关', () => {
    const onSave = vi.fn()
    const view = (config: Record<string, unknown>) =>
      <AdvancedSettings config={config} pending={false} saved={false} onSave={onSave} />
    const { rerender } = render(view({}))
    const toggle = screen.getByRole('switch', { name: '敏感信息检查' })
    expect(toggle).not.toBeChecked()
    for (const enabled of [true, false]) {
      fireEvent.click(toggle)
      fireEvent.click(screen.getByRole('button', { name: '保存高级配置' }))
      const globalChanges = { web: { sensitive_input_check: enabled } }
      expect(onSave).toHaveBeenLastCalledWith({ label: '保存高级配置', globalChanges })
      rerender(view(globalChanges))
      expect(toggle).toHaveAttribute('aria-checked', String(enabled))
    }
  })

  it.each([{ extraction_mode: 'on_commit' }, { auto_extract_on_commit: true }])('shows legacy extraction as background without saving the alias: %o', memory => {
    const onSave = vi.fn()
    render(<AdvancedSettings config={{ memory }} pending={false} saved={false} onSave={onSave} />)
    const mode = screen.getByRole('combobox', { name: '记忆提取模式' })
    expect(mode).toHaveValue('background')
    expect(screen.queryByRole('spinbutton', { name: '状态记忆晋升阈值' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '保存高级配置' }))
    expect(onSave).not.toHaveBeenCalled()
    fireEvent.change(mode, { target: { value: 'disabled' } })
    fireEvent.click(screen.getByRole('button', { name: '保存高级配置' }))
    expect(onSave).toHaveBeenCalledWith({ label: '保存高级配置', globalChanges: { memory: { extraction_mode: 'disabled' } } })
  })
  it('saves only changed global fields with nested paths, explicit null and ordered retry delays', () => {
    const onSave = vi.fn()
    render(<AdvancedSettings config={{ memory: { profile: 'companion' }, message: { max_workers: 8 } }} pending={false} saved={false} onSave={onSave} />)
    const candidates = screen.getByRole('spinbutton', { name: '每批候选记忆上限' })
    expect(candidates).toHaveValue(60)
    expect(candidates).toHaveAttribute('max', '80')
    fireEvent.change(candidates, { target: { value: '80' } })
    fireEvent.change(screen.getByRole('combobox', { name: '默认记忆模式' }), { target: { value: 'work' } })
    fireEvent.change(screen.getByRole('spinbutton', { name: '关系记忆晋升阈值' }), { target: { value: '' } })
    fireEvent.change(screen.getByRole('spinbutton', { name: '媒体资源存活时间（秒）' }), { target: { value: '180' } })
    fireEvent.change(screen.getByRole('textbox', { name: '标题摘要重试间隔（秒）' }), { target: { value: '2, 5, 10' } })
    fireEvent.click(screen.getByRole('button', { name: '保存高级配置' }))
    expect(onSave).toHaveBeenCalledExactlyOnceWith({ label: '保存高级配置', globalChanges: {
      memory: { profile: 'work', extraction_max_candidates_per_batch: 80, domain_rules: { relation: { upgrade_threshold: null } } },
      media_assets: { ttl_seconds: 180 }, history_summary: { retry_delays_seconds: [2, 5, 10] },
    } })
    expect(screen.queryByRole('spinbutton', { name: '周记忆下一层' })).not.toBeInTheDocument()
    expect(screen.queryByText('Provider 访问范围')).not.toBeInTheDocument()
  })

  it('rejects invalid numeric input before issuing a patch', () => {
    const onSave = vi.fn()
    render(<AdvancedSettings config={{}} pending={false} saved={false} onSave={onSave} />)
    fireEvent.change(screen.getByRole('spinbutton', { name: '消息工作线程数' }), { target: { value: '0' } })
    fireEvent.click(screen.getByRole('button', { name: '保存高级配置' }))
    expect(onSave).toHaveBeenCalledExactlyOnceWith({ label: '保存高级配置' }, expect.stringContaining('消息工作线程数'))
  })

  it('saves the maintenance policy without changing the schedule or extraction policy', () => {
    const onSave = vi.fn()
    render(<AdvancedSettings config={{}} pending={false} saved={false} onSave={onSave} />)
    const mode = screen.getByRole('combobox', { name: '定时碎片整理模式' })
    expect(mode).toHaveValue('auto')
    expect(screen.getByRole('option', { name: '仅统计重复项' })).toHaveValue('preview')
    fireEvent.change(mode, { target: { value: 'exact' } })
    fireEvent.click(screen.getByRole('button', { name: '保存高级配置' }))
    expect(onSave).toHaveBeenCalledExactlyOnceWith({ label: '保存高级配置', globalChanges: {
      memory: { fragment_maintenance: 'exact' },
    } })
  })

  it('validates Beijing times, then saves them in order without duplicates', () => {
    const onSave = vi.fn()
    render(<AdvancedSettings config={{ agents: { daily_memory_review_time: '02:00' } }}
      pending={false} saved={false} onSave={onSave} />)
    const input = screen.getByRole('textbox', { name: '每日记忆整理时间' })
    const save = screen.getByRole('button', { name: '保存高级配置' })
    expect(input).toHaveValue('02:00')
    for (const value of ['02:00,', '24:00', '']) {
      fireEvent.change(input, { target: { value } })
      fireEvent.click(save)
      expect(onSave).toHaveBeenLastCalledWith({ label: '保存高级配置' }, expect.stringContaining('每日记忆整理时间'))
    }
    fireEvent.change(input, { target: { value: ' 21:00，02:00, 14:30, 02:00 ' } })
    fireEvent.click(save)
    expect(onSave).toHaveBeenLastCalledWith({ label: '保存高级配置', globalChanges: {
      agents: { daily_memory_review_time: '02:00, 14:30, 21:00' },
    } })
  })

  it('loads actual values after save and does not overwrite untouched fields', () => {
    const onSave = vi.fn()
    const app = render(<AdvancedSettings config={{ media_assets: { ttl_seconds: 180 }, tools: { enabled: false } }} pending={false} saved={false} onSave={onSave} />)
    expect(screen.getByRole('switch', { name: '允许调用工具' })).not.toBeChecked()
    fireEvent.change(screen.getByRole('spinbutton', { name: '媒体资源存活时间（秒）' }), { target: { value: '240' } })
    app.rerender(<AdvancedSettings config={{ media_assets: { ttl_seconds: 240 }, tools: { enabled: false } }} pending={false} saved onSave={onSave} />)
    expect(screen.getByRole('spinbutton', { name: '媒体资源存活时间（秒）' })).toHaveValue(240)
    fireEvent.click(screen.getByRole('button', { name: '保存高级配置' }))
    expect(onSave).not.toHaveBeenCalled()
  })
})
