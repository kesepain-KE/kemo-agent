import { useLayoutPreferences } from '../hooks/useLayoutPreferences'
import { beforeEach, describe, expect, it } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { useUiStore } from './ui'

describe('useUiStore', () => {
  beforeEach(() => {
    localStorage.clear()
    useUiStore.setState({ theme: 'light', fontSize: 'medium', drawerOpen: false })
  })

  it('默认使用中等字号', () => {
    const { result } = renderHook(() => useUiStore())
    expect(result.current.fontSize).toBe('medium')
  })

  it('持久化主题、字号', () => {
    const { result } = renderHook(() => useUiStore())
    act(() => {
      result.current.setTheme('dark')
      result.current.setFontSize('large')
    })
    expect(localStorage.getItem('kemo-theme')).toBe('dark')
    expect(localStorage.getItem('kemo-font-size')).toBe('large')
  })

  it('继承旧收起状态，并分别保存不同用户的桌面侧栏与密度', () => {
    localStorage.setItem('kemo-sidebar', 'collapsed')
    const { result, rerender } = renderHook((user: string) => useLayoutPreferences(user), { initialProps: 'a' })
    expect(result.current[0].sidebar).toBe('hidden')
    act(() => result.current[1]({ sidebar: 'rail', density: 'dense' }))
    expect(JSON.parse(localStorage.getItem('kemo-layout:a')!)).toMatchObject({ sidebar: 'rail', density: 'dense' })
    rerender('b')
    expect(result.current[0]).toMatchObject({ sidebar: 'hidden', density: 'comfortable' })
    rerender('a')
    expect(result.current[0]).toMatchObject({ sidebar: 'rail', density: 'dense' })
  })
})
