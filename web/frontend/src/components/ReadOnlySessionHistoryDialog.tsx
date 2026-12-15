import { t as tr, useLanguage } from '../i18n'
import { useEffect, useState } from 'react'
import { useInfiniteQuery } from '@tanstack/react-query'
import { createPortal } from 'react-dom'
import { Archive, LoaderCircle, X } from 'lucide-react'
import { ApiError, getHistory } from '../api/client'
import type { HistoryMessage, SessionSummary } from '../types/api'
import { formatDateTime } from './ModuleUi'
import { sessionDisplayName } from '../utils/sessionDisplayName'
import styles from './ReadOnlySessionHistoryDialog.module.css'

const PAGE_SIZE = 40

function sourceLabel(session: SessionSummary) {
  const source = session.source || 'web'
  if (source === 'web') return '网页版'
  if (source === 'app') return 'APP版'
  if (source === 'cli') return 'CLI'
  if (source.startsWith('background:cron:')) return tr('定时任务')
  if (source.startsWith('message:')) return session.bound_platform || source.slice(8) || tr('外部消息')
  return source
}

function roleLabel(role: string) {
  if (role === 'user') return tr('用户')
  if (role === 'assistant') return '智能体'
  if (role === 'tool') return tr('工具')
  if (role === 'system') return '系统'
  return role || '消息'
}

function messageKey(message: HistoryMessage, index: number) {
  return `${message.role}:${index}:${message.content.slice(0, 32)}`
}

export function ReadOnlySessionHistoryDialog({
  user,
  session,
  onClose,
}: {
  user: string
  session: SessionSummary | null
  onClose: () => void
}) {
  // 退场动画：session 置空后先播放 150ms 淡出再卸载；减弱动效时立即卸载。
  const [renderedSession, setRenderedSession] = useState(session)
  const [closing, setClosing] = useState(false)

  useEffect(() => {
    if (session) {
      setRenderedSession(session)
      setClosing(false)
      return
    }
    if (!renderedSession) return
    if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
      setRenderedSession(null)
      return
    }
    setClosing(true)
  }, [session, renderedSession])

  useEffect(() => {
    if (!closing) return
    const timer = window.setTimeout(() => {
      setRenderedSession(null)
      setClosing(false)
    }, 150)
    return () => window.clearTimeout(timer)
  }, [closing])

  if (!renderedSession) return null
  return <ReadOnlySessionHistoryDialogContent
    user={user}
    session={renderedSession}
    closing={closing}
    onClose={closing ? () => undefined : onClose}
  />
}

function ReadOnlySessionHistoryDialogContent({
  user,
  session,
  closing,
  onClose,
}: {
  user: string
  session: SessionSummary
  closing: boolean
  onClose: () => void
}) {
  useLanguage()
  const source = session.source || 'web'
  const history = useInfiniteQuery({
    queryKey: ['readonly-history', user, source, session.session_id],
    queryFn: ({ pageParam }) => getHistory(user, session.session_id, {
      source,
      limit: PAGE_SIZE,
      before: pageParam,
    }),
    initialPageParam: undefined as number | undefined,
    getNextPageParam: (lastPage) => lastPage.pagination?.has_more_before
      ? lastPage.pagination.next_before ?? undefined
      : undefined,
    enabled: Boolean(user),
    retry: false,
  })

  if (typeof document === 'undefined') return null
  const pages = history.data?.pages || []
  const messages = [...pages].reverse().flatMap((page) => page.messages || [])
  const memoryStatus = session.memory_status || 'unknown'
  // memory_last_error is an audit record and intentionally survives a later
  // successful retry.  It must not be presented as a current failure once
  // the cursor has caught up with the target.
  const hasCurrentMemoryFailure = memoryStatus === 'failed'
  const processed = Math.max(0, session.memory_processed_seq || 0)
  const target = Math.max(0, session.memory_target_seq || session.last_seq || 0)
  const isCronSource = source.startsWith('background:cron:')
  const historyErrorMessage = history.error instanceof ApiError && history.error.status === 404
    ? isCronSource
      ? '这条历史归档已不存在，可能已经超过定时任务历史保留期。'
      : '这条历史归档已不存在，可能已被清理或超过历史保留期。'
    : history.error instanceof ApiError && history.error.status === 400
      ? '该会话来源不支持只读历史访问。'
      : '历史归档暂时读取失败，请稍后重试。'

  return createPortal(
    <div className={`${styles.layer} ${closing ? styles.closing : ''}`} onMouseDown={(event) => { if (event.target === event.currentTarget && !closing) onClose() }}>
      <section className={styles.dialog} role="dialog" aria-modal="true" aria-hidden={closing || undefined} aria-label={tr('只读历史归档')}>
        <header className={styles.header}>
          <span className={styles.icon}><Archive size={19} /></span>
          <span className={styles.heading}>
            <strong>{sessionDisplayName(session)}</strong>
            <small>{sourceLabel(session)} · {tr('{rounds} 次整合 · {cards} 张卡片', { rounds: session.integration_count || 0, cards: session.last_seq || 0 })} · {formatDateTime(session.updated_at)}</small>
          </span>
          <button type="button" onClick={onClose} aria-label={tr('关闭历史归档')}><X size={18} /></button>
        </header>
        <div className={styles.statusGrid}>
          <span><small>{tr("来源")}</small><strong>{sourceLabel(session)}</strong></span>
          <span><small>{tr('会话状态')}</small><strong>{session.state === 'closed' ? tr('已归档') : session.run_state === 'running' ? tr('渠道使用中') : tr('已保存')}</strong></span>
          <span><small>{tr('记忆状态')}</small><strong>{memoryStatus}</strong></span>
          <span><small>{tr('记忆进度')}</small><strong>{processed}/{target}</strong></span>
        </div>
        {session.summary?.trim() && <div className={styles.summary}><small>{tr("历史摘要")}</small><p>{session.summary}</p></div>}
        {hasCurrentMemoryFailure && session.memory_last_error?.message && <div className={styles.error}>{tr('记忆整理失败：')}{session.memory_last_error.message}</div>}
        <div className={styles.messages}>
          {history.isLoading && <div className={styles.empty}><LoaderCircle className={styles.spinning} size={20} />{tr('正在读取归档…')}</div>}
          {history.isError && <div className={`${styles.empty} ${styles.error}`}>{historyErrorMessage}</div>}
          {!history.isLoading && !history.isError && history.hasNextPage && <button
            type="button"
            className={styles.loadMore}
            disabled={history.isFetchingNextPage}
            onClick={() => { void history.fetchNextPage() }}
          >
            {history.isFetchingNextPage && <LoaderCircle className={styles.spinning} size={14} />}
            {history.isFetchingNextPage ? tr('读取中…') : tr('读取更早记录')}
          </button>}
          {!history.isLoading && !history.isError && messages.map((message, index) => <article
            key={messageKey(message, index)}
            className={`${styles.message} ${styles[`role_${message.role}`] || ''}`}
          >
            <small>{roleLabel(message.role)}</small>
            <pre>{message.content}</pre>
            {message.attachments?.length ? <div className={styles.attachments}>{message.attachments.map((attachment) => <span key={attachment.asset_id || attachment.relative_path}>{attachment.name}</span>)}</div> : null}
          </article>)}
          {!history.isLoading && !history.isError && messages.length === 0 && <div className={styles.empty}>{tr('这条归档没有可显示的消息正文。')}</div>}
        </div>
        <footer>{tr('只读查看：网页不会接管、续写或修改来自 APP、CLI、定时任务与外部消息渠道的会话。')}</footer>
      </section>
    </div>,
    document.body,
  )
}
