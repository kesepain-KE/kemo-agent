import { useEffect, useState } from 'react'
import { useInfiniteQuery } from '@tanstack/react-query'
import { getSessions } from '../api/client'
import { isHistoryTagNotFound } from '../api/historyTags'
import { RecentSessionFilter, type RecentFilter } from './RecentSessionFilter'
import type { SessionSummary } from '../types/api'
import { t, useLanguage } from '../i18n'
import { KemoIcon, ReferenceIcon } from './KemoIcon'
import { SessionActions, type SessionActionCallbacks } from './SessionActions'
import styles from './SessionActions.module.css'
import { sessionDisplayName } from '../utils/sessionDisplayName'

interface Props extends SessionActionCallbacks {
  sessions: SessionSummary[]
  activeSessionId: string
  switching: boolean
  user: string
  inactive: boolean
  onHistory: () => void
  onOpen: (sessionId: string) => void
}

function sessionShortcuts(sessions: SessionSummary[], activeId: string) {
  const pinned = sessions.filter(item => item.pinned)
  const other = sessions.filter(item => !item.pinned)
  const recent = other.slice(0, 8)
  const current = other.find(item => item.session_id === activeId)
  if (current && !recent.includes(current)) recent[recent.length - 1] = current
  return [...pinned, ...recent]
}

const all: RecentFilter = { pinned: false, favorite: false }

export function RecentSessionList({ user, inactive, sessions, activeSessionId, switching, onOpen, onHistory, ...actions }: Props) {
  useLanguage()
  const [filter, setFilter] = useState(all)
  const { pinned, favorite, tagId, recentFirst = false } = filter
  const filtered = Boolean(recentFirst || pinned || favorite || tagId)
  const matches = useInfiniteQuery({
    queryKey: ['history-sessions', user, { sidebar: true, favorite, tagId, pinned, recentFirst }],
    enabled: Boolean(user && filtered && !inactive),
    initialPageParam: '',
    queryFn: ({ pageParam, signal }) => getSessions(user, '', 50, pageParam, 'web', '', favorite, signal, tagId, { recentFirst, pinnedOnly: pinned }),
    getNextPageParam: page => page.has_more ? page.next_cursor || undefined : undefined,
    retry: false,
  })
  useEffect(() => {
    if (tagId && isHistoryTagNotFound(matches.error)) setFilter({ pinned, favorite, recentFirst })
  }, [matches.error, tagId, pinned, favorite, recentFirst])

  const rows = filtered ? matches.data?.pages.flatMap(page => page.sessions) ?? [] : []
  const visible = filtered
    ? rows.filter(item => (!pinned || item.pinned) && (item.source || 'web') === 'web')
    : sessionShortcuts(sessions, activeSessionId)
  const unique = filtered ? [...new Map(visible.map(item => [item.session_id, item])).values()] : visible
  return <section className="sidebar-recent-group" aria-label={t('最近对话')}>
    <RecentSessionFilter user={user} inactive={inactive} value={filter} onChange={setFilter} />
    <div className="sidebar-session-list" key={JSON.stringify([recentFirst, pinned, favorite, tagId])}>
      {unique.map(session => {
        const displayName = sessionDisplayName(session)
        return <SessionActions key={session.session_id} session={session} {...actions}
          onOpen={() => onOpen(session.session_id)} openDisabled={switching}
          deleteDisabled={switching}>
          {(trigger, onContextMenu) => <div className={styles.recent} onContextMenu={onContextMenu}>
            <button className={`session-item ${session.session_id === activeSessionId ? 'is-active' : ''}`}
              onClick={() => onOpen(session.session_id)} disabled={switching}
              title={displayName}>
              <ReferenceIcon name="chat" small /><span className="si-title">{displayName || t('未命名对话')}</span>
              {session.pinned && <KemoIcon name="pin" size={12} className={styles.badge} label={t('已置顶')} />}
              {session.favorite && <KemoIcon name="star" size={12} className={styles.badge} filled label={t('已收藏')} />}
              {session.summary_status === 'failed' && <span className="dot dot-warning" />}
              <span className="si-time">{session.integration_count || 0} 次整合</span>
            </button>{trigger}
          </div>}
        </SessionActions>
      })}
      {filtered && <>
        {matches.isLoading ? <span role="status">{t('加载中…')}</span>
          : matches.isError ? <button className="btn btn-ghost btn-sm" onClick={() => void (matches.isFetchNextPageError
            ? matches.fetchNextPage() : matches.refetch())}>{t('重试')}</button>
          : !unique.length ? <span role="status">{t('没有匹配的对话')}</span>
          : matches.hasNextPage && <button className="btn btn-ghost btn-sm" disabled={matches.isFetching}
            onClick={() => void matches.fetchNextPage()}>{matches.isFetchingNextPage ? t('加载中…') : t('加载更多')}</button>}
      </>}
      <button className="btn btn-ghost btn-sm" onClick={onHistory}><ReferenceIcon name="history" small />{t('浏览全部历史')}</button>
    </div>
  </section>
}
