import { useState } from 'react'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { SpringSelect } from './SpringSelect'
import { SpringDateInput } from './SpringDateInput'

function SortForm({ change }: { change: (value: string) => void }) {
  const [value, setValue] = useState('name')
  return <form aria-label="文件">
    <label htmlFor="sort">文件排序</label>
    <SpringSelect id="sort" name="sort" required value={value}
      onChange={event => { change(event.target.value); setValue(event.target.value) }}>
      <option value="name">按名称</option>
      <option value="hidden" hidden>内部</option>
      <option value="locked" disabled>不可用</option>
      <option value="updated">按更新时间</option>
      <option value="type">按类型</option>
      <option value="size">按大小</option>
    </SpringSelect>
    <button type="button">下一项</button>
  </form>
}

describe('弹性选择器', () => {
  it.each([1, 2, 3, 4])('%i 个可见选项不显示搜索，列表直接接收键盘操作', count => {
    const change = vi.fn()
    render(<SpringSelect aria-label="排序" onChange={event => change(event.target.value)}>
      <option hidden value="">内部</option>
      {Array.from({ length: count }, (_, i) => <option key={i} value={i}>选项{i}</option>)}
    </SpringSelect>)
    const trigger = screen.getByRole('combobox')
    fireEvent.click(trigger)
    const list = screen.getByRole('listbox')
    expect(screen.queryByPlaceholderText('搜索选项')).toBeNull()
    expect(list).toHaveFocus()
    fireEvent.keyDown(list, { key: 'ArrowUp' })
    expect(document.getElementById(list.getAttribute('aria-activedescendant')!)).toHaveTextContent('选项' + (count - 1))
    fireEvent.keyDown(list, { key: 'Enter' })
    expect(change).toHaveBeenCalledExactlyOnceWith(String(count - 1))
    expect(trigger).toHaveFocus()
  })

  it('按实际高度选择方向，下面够放短菜单时不因最大高度向上翻', () => {
    render(<SpringSelect aria-label="排序"><option>按名称</option></SpringSelect>)
    const trigger = screen.getByRole('combobox')
    const rect = vi.spyOn(trigger, 'getBoundingClientRect')
    const bottom = window.innerHeight - 170
    rect.mockReturnValue({ top: bottom - 30, bottom, left: 20, width: 100 } as DOMRect)
    fireEvent.click(trigger)
    const popup = screen.getByRole('listbox').parentElement!
    Object.defineProperty(popup, 'offsetHeight', { value: 132 })
    fireEvent.resize(window)
    expect(popup.style.top).toBe((bottom + 8) + 'px')
    rect.mockReturnValue({ top: bottom + 70, bottom: bottom + 100, left: 20, width: 100 } as DOMRect)
    fireEvent.resize(window)
    expect(popup.style.top).toBe('auto')
    expect(popup.dataset.edge).toBe('bottom')
  })

  it('向上打开后搜索只剩一项不会翻到下方', () => {
    render(<SortForm change={vi.fn()} />)
    const trigger = screen.getByRole('combobox')
    const bottom = window.innerHeight - 170
    vi.spyOn(trigger, 'getBoundingClientRect').mockReturnValue({ top: bottom - 30, bottom, left: 20, width: 100 } as DOMRect)
    fireEvent.click(trigger)
    const popup = screen.getByRole('listbox').parentElement!
    let height = 252
    Object.defineProperty(popup, 'offsetHeight', { get: () => height })
    fireEvent.resize(window)
    expect(popup.dataset.edge).toBe('bottom')
    fireEvent.change(screen.getByPlaceholderText('搜索选项'), { target: { value: '大小' } })
    height = 92
    fireEvent.resize(window)
    expect(popup.dataset.edge).toBe('bottom')
  })

  it('方向键跳过不可用项、首尾循环；Enter 只提交一次并保留原生表单值', () => {
    const change = vi.fn()
    render(<SortForm change={change} />)
    const select = screen.getByRole('combobox', { name: '文件排序' })
    fireEvent.keyDown(select, { key: 'ArrowDown' })
    const search = screen.getByRole('combobox', { name: '搜索选项' })
    const list = screen.getByRole('listbox')
    expect(within(list).getAllByRole('option')).toHaveLength(5)
    expect(search).toHaveFocus()
    expect(search).toHaveAttribute('aria-controls', list.id)
    expect(within(list).queryByText('内部')).toBeNull()
    const active = () => document.getElementById(search.getAttribute('aria-activedescendant')!)
    expect(active()).toHaveTextContent('按名称')
    fireEvent.keyDown(search, { key: 'ArrowUp' })
    expect(active()).toHaveTextContent('按大小')
    fireEvent.keyDown(search, { key: 'ArrowDown' })
    fireEvent.keyDown(search, { key: 'ArrowDown' })
    expect(active()).toHaveTextContent('按更新时间')
    fireEvent.keyDown(search, { key: 'Enter' })
    expect(change).toHaveBeenCalledExactlyOnceWith('updated')
    expect(new FormData(screen.getByRole('form') as HTMLFormElement).get('sort')).toBe('updated')
    expect(select).toHaveFocus()
    expect(select).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByRole('listbox')).toBeNull()
  })

  it('搜索实时高亮但不拆读名称，无匹配、输入法确认和禁用选项均不提交', () => {
    const change = vi.fn()
    render(<SortForm change={change} />)
    fireEvent.click(screen.getByLabelText('文件排序'))
    const search = screen.getByLabelText('搜索选项', { selector: 'input' })
    const list = within(screen.getByRole('listbox'))
    fireEvent.click(list.getByText('不可用'))
    fireEvent.change(search, { target: { value: '没有' } })
    expect(search).toHaveFocus()
    expect(search).not.toHaveAttribute('aria-activedescendant')
    expect(screen.getByRole('status')).toHaveTextContent('没有匹配的选项')
    fireEvent.keyDown(search, { key: 'Enter' })
    fireEvent.change(search, { target: { value: ' 时间 ' } })
    expect(list.getByRole('option', { name: '按更新时间' }).querySelector('mark')).toHaveTextContent('时间')
    fireEvent.keyDown(search, { key: 'Enter', isComposing: true })
    expect(change).not.toHaveBeenCalled()
    fireEvent.click(list.getByText('时间'))
    expect(change).toHaveBeenCalledExactlyOnceWith('updated')
  })

  it('Escape 回焦；外部点击、焦点移走和卸载不会误选或留下弹层', () => {
    const change = vi.fn()
    const { unmount } = render(<SortForm change={change} />)
    const select = screen.getByLabelText('文件排序')
    fireEvent.click(select)
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(select).toHaveFocus()
    fireEvent.click(select)
    fireEvent.pointerDown(document.body)
    expect(screen.queryByRole('listbox')).toBeNull()
    fireEvent.click(select)
    fireEvent.focusIn(screen.getByText('下一项'))
    expect(screen.queryByRole('listbox')).toBeNull()
    fireEvent.click(select)
    unmount()
    expect(screen.queryByRole('listbox')).toBeNull()
    expect(change).not.toHaveBeenCalled()
  })

  it('原生多选和禁用表单不接管弹出动作', () => {
    render(<><SpringSelect disabled><option>不可用</option></SpringSelect>
      <SpringSelect multiple defaultValue={['1', '2']}><option>1</option><option>2</option></SpringSelect></>)
    fireEvent.click(screen.getByRole('combobox'))
    expect(screen.getByRole('listbox')).toHaveValue(['1', '2'])
    expect(screen.queryByPlaceholderText('搜索选项')).toBeNull()
  })

  it('任务日期允许未来时间，修改日期不改变原本的时分秒', () => {
    const change = vi.fn()
    render(<SpringDateInput label="执行时刻" type="datetime-local" step={1}
      defaultValue="2099-03-11T09:15:30" onValue={change} />)
    const native = document.querySelector<HTMLInputElement>('input[type="datetime-local"]')!
    const expected = native.value.replace('2099-03-11', '2099-03-12')
    const toggle = screen.getByRole('button', { name: '执行时刻 · 日历' })
    fireEvent.click(toggle)
    const selected = screen.getByRole('button', { name: '2099年3月11日' })
    expect(selected).toHaveFocus()
    fireEvent.keyDown(selected, { key: 'ArrowRight' })
    const next = screen.getByRole('button', { name: '2099年3月12日' })
    expect(next).toHaveFocus()
    expect(change).not.toHaveBeenCalled()
    fireEvent.click(next)
    expect(change).toHaveBeenCalledExactlyOnceWith(expected)
    expect(native.value).toBe(expected)
    expect(toggle).toHaveFocus()
    expect(screen.queryByRole('dialog')).toBeNull()
  })
})
