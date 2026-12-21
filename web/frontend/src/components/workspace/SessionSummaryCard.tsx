import { manualRefresh } from '../../reference/shared.js'
import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { getSessionSummary, sessionSummaryKey } from '../../api/sessionSummary'
import { t, useLanguage } from '../../i18n'
import { KemoIcon } from '../KemoIcon'
import { copyText } from '../../utils/clipboard'
import { copyFeedbackDuration } from '../../utils/copyFeedback'
import { MarkdownMessage } from '../Chat/MarkdownMessage'
import styles from './Workspace.module.css'

export function SessionSummaryCard({ user, sessionId }: { user: string; sessionId: string }) {
  const language = useLanguage()
  const query = useQuery({
    queryKey: sessionSummaryKey(user, sessionId),
    queryFn: ({ signal }) => getSessionSummary(user, sessionId, signal),
    enabled: Boolean(sessionId), staleTime: 0, retry: false,
  })
  const [feedback, setFeedback] = useState('')
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  useEffect(() => () => clearTimeout(timer.current), [])
  if (!sessionId) return <p className={styles.empty}>{t('未选择对话')}</p>

  const summary = query.data?.summary
  const stats = query.data?.context_stats
  const number = new Intl.NumberFormat(language)
  const copyLabel = t(summary?.format === 'json' ? '复制 JSON' : '复制 Markdown')
  const copy = async () => {
    if (!summary) return
    clearTimeout(timer.current)
    try {
      await copyText(summary.checkpoint_text)
      setFeedback('已复制')
    } catch {
      setFeedback('复制失败')
    }
    timer.current = setTimeout(() => setFeedback(''), copyFeedbackDuration())
  }

  return <>
    <div className={styles.toolbar}>
      <strong className={styles.summaryTitle}>{t('摘要卡片')}</strong>
      <span className={styles.status} role="status">{feedback ? t(feedback) : ''}</span>
      <button type="button" className={styles.icon} aria-label={t('刷新')} title={t('刷新')}
        onClick={() => void manualRefresh(() => query.refetch())} disabled={query.isFetching}><KemoIcon name="refresh" /></button>
      <button type="button" className={styles.icon} aria-label={copyLabel} title={copyLabel}
        onClick={() => void copy()} disabled={!summary}><KemoIcon name="copy" /></button>
    </div>
    {stats && <div className={styles.summaryStats}>
      {summary && <>
        <span>{t('第 {n} 次压缩', { n: summary.compression_stage })}</span>
        <span>{t('覆盖至 #{n}', { n: summary.covered_through_seq })}</span>
        <span>{t('本次折叠 {n} 张', { n: number.format(summary.absorbed_count) })}</span>
        <span>{t('摘要 {n} Token', { n: number.format(summary.view_tokens) })}</span>
      </>}
      <span>{t('活跃历史 {n} Token', { n: number.format(stats.active_tokens) })}</span>
      <span>{t('最新卡片 #{n}', { n: stats.last_seq })}</span>
    </div>}
    {query.isError && <p className={styles.hint} role="alert">{t('摘要读取失败')}: {query.error.message}</p>}
    {query.isPending ? <p className={styles.hint} role="status">{t('加载中…')}</p>
      : summary ? <div className={styles.summaryBody}>
        {summary.format === 'markdown' ? <MarkdownMessage content={summary.checkpoint_text} inlineWidgets={false} />
          : <pre className={styles.summaryJson}>{summary.checkpoint_text}</pre>}
        {summary.retained_user_seqs.length > 0 && <details className={styles.summaryRefs}>
          <summary>{t('保留的用户原话')}</summary>
          <p>{summary.retained_user_seqs.map(seq => `#${seq}`).join(' · ')}</p>
        </details>}
      </div> : !query.isError && <p className={styles.empty}>{t('当前对话还没有压缩摘要。')}</p>}
  </>
}
