import { useState } from 'react'
import type { SessionSummary } from '../types/api'

export type Sidebar = 'expanded' | 'rail' | 'hidden'
export const densities = { comfortable: '舒适', compact: '紧凑', dense: '高密度' }

interface Layout {
  sidebar?: Sidebar
  density: keyof typeof densities
  pinnedCollapsed: boolean
  followLatest: boolean
}

function read(user: string): Layout {
  const fallback: Layout = { density: 'comfortable', pinnedCollapsed: false, followLatest: true }
  try {
    const saved = JSON.parse(localStorage.getItem('kemo-layout:' + user) || '{}')
    return {
      sidebar: ['expanded', 'rail', 'hidden'].includes(saved.sidebar) ? saved.sidebar
        : localStorage.getItem('kemo-sidebar') === 'collapsed' ? 'hidden' : undefined,
      density: Object.hasOwn(densities, saved.density) ? saved.density : fallback.density,
      followLatest: saved.followLatest !== false,
      pinnedCollapsed: saved.pinnedCollapsed === true || (Array.isArray(saved.folded) && saved.folded.includes('pinned')),
    }
  } catch { return fallback }
}

export function useLayoutPreferences(user: string) {
  const [state, setState] = useState(() => ({ user, layout: read(user) }))
  if (state.user !== user) setState({ user, layout: read(user) })
  const update = (patch: Partial<Layout>) => {
    const layout = { ...state.layout, ...patch }
    setState({ user, layout })
    try {
      if (user) localStorage.setItem('kemo-layout:' + user, JSON.stringify(layout))
    } catch { /* In-memory preferences still work in private mode. */ }
  }
  return [state.layout, update] as const
}

export function sessionShortcuts(sessions: SessionSummary[], activeId: string) {
  const pinned = sessions.filter(item => item.pinned)
  const other = sessions.filter(item => !item.pinned)
  const recent = other.slice(0, 8)
  const current = other.find(item => item.session_id === activeId)
  if (current && !recent.includes(current)) recent[recent.length - 1] = current
  return { pinned, recent }
}
