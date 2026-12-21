import { useEffect, useId, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ChevronDown, ListTodo } from 'lucide-react'
import { getRunTodo, type TodoBoard } from '../api/todo'
import { t } from '../i18n'
import { HoverPreview } from './HoverPreview'
import shared from './TaskPlanBubble.module.css'
import styles from './RunTodoCard.module.css'

const itemLabels = {
  pending: '待处理', in_progress: '进行中', completed: '已完成', blocked: '受阻',
  skipped: '已跳过', cancelled: '已取消', superseded: '已替代',
} as const
const stopLabels: Record<string, string> = {
  completed: '已完成', partial: '部分完成', failed: '失败', cancelled: '已取消', limited: '受限结束',
}
const gateLabels: Record<string, string> = {
  todo_goal_review: '已收到新的引导，等待核对目标。',
  todo_incomplete: 'Todo 仍未完成。',
  todo_verification_failed: '未通过全部严格验收。',
  no_progress_limit: '多次纠偏后仍无进展，本轮已结束。',
  run_retry_exhausted: '重试次数已用完，未完成步骤仍保留。',
  completion_deadline: '依赖未能正常收尾，本轮未成功完成。',
}

export function useRunTodo(user: string, sessionId: string, running: boolean, runId: string, historyRevision: number) {
  const { data, isError, refetch } = useQuery({
    queryKey: ['run-todo', user, 'web', sessionId],
    queryFn: ({ signal }) => getRunTodo(user, sessionId, signal),
    enabled: Boolean(user && sessionId),
    retry: false,
    refetchInterval: query => running || query.state.data?.board?.finished === false ? 1000 : false,
  })
  useEffect(() => {
    if (user && sessionId) void refetch({ cancelRefetch: false })
  }, [user, sessionId, running, runId, historyRevision, refetch])
  const board = data?.board
  return {
    board: board && (!running || board.run_id === runId) ? board : null,
    error: Boolean(user && sessionId && isError),
  }
}

export function HistoricalRunTodo({ user, sessionId, integrationId }: {
  user: string; sessionId: string; integrationId: string
}) {
  const query = useQuery({
    queryKey: ['run-todo', user, 'web', sessionId, integrationId],
    queryFn: ({ signal }) => getRunTodo(user, sessionId, signal, integrationId),
    retry: false,
  })
  if (query.isPending) return <div className={styles.historyStatus} role="status">{t('正在加载…')}</div>
  if (query.isSuccess && !query.data.board) {
    return <div className={styles.historyStatus} role="status">{t('暂无数据')}</div>
  }
  return <RunTodoCard board={query.data?.board ?? null} error={query.isError} historical />
}

export function RunTodoCard({ board, error, historical = false }: {
  board: TodoBoard | null; error: boolean; historical?: boolean
}) {
  const [collapsed, setCollapsed] = useState(false)
  const id = useId()
  const current = board?.items.filter(item => item.status !== 'superseded') ?? []
  const completed = current.filter(item => item.status === 'completed').length
  const done = board?.finished && board.run_status === 'completed' && !board.needs_review && !error
  const reason = board?.gate_reason ?? (board?.needs_review ? 'todo_goal_review' : null)
  const endReason = reason === 'todo_ended' ? board?.end_reason : null
  const notice = reason && gateLabels[reason] ? t(gateLabels[reason]) : ''
  const endText = endReason ? t('结束原因') + '：' + endReason : ''
  return <section className={`${shared.taskPlanBubble} ${styles.card}${historical ? ' ' + styles.historical : ''}`}
    aria-label={t('Todo 清单')} data-complete={done || undefined}>
    <header className={styles.header}>
      <div className={styles.heading}>
        <ListTodo size={17} aria-hidden="true" />
        <strong title={!historical || collapsed ? board?.goal : undefined}>{t('Todo 清单')}</strong>
        {board && <span className={styles.count}>
          {!!current.length && <svg className={styles.ring} viewBox="0 0 20 20" aria-hidden="true">
            <circle cx="10" cy="10" r="8" />
            <circle cx="10" cy="10" r="8" pathLength="100" strokeDasharray="100"
              strokeDashoffset={100 - completed / current.length * 100} />
          </svg>}
          <span key={completed}>{completed}/{current.length}</span>
        </span>}
        {board && <button type="button" className={shared.iconButton} aria-expanded={!collapsed}
          aria-controls={id} aria-label={t(collapsed ? '展开 Todo 清单' : '收起 Todo 清单')}
          onClick={() => setCollapsed(value => !value)}>
          <ChevronDown size={16} aria-hidden="true" />
        </button>}
      </div>
      {board && !collapsed && <>
        {board.goal && (historical
          ? <HoverPreview className={styles.goal} preview={board.goal}>{board.goal}</HoverPreview>
          : <div className={styles.goal} title={board.goal}>{board.goal}</div>)}
        <div className={styles.meta}>
          <span>{t(board.mode === 'strict' ? '严格验收' : '辅助模式 · 未做客观验收')}</span>
          {board.finished && <span>{t(stopLabels[board.run_status] ?? '已结束')}</span>}
          {board.waiting_for_guidance && <span role="status">{t('等待引导')}</span>}
        </div>
        {notice && <p className={styles.notice}>{notice}</p>}
      </>}
      {error && <p className={styles.notice} role="status">{t('Todo 读取失败，暂未确认最新进度。')}</p>}
    </header>
    <div id={id} className={styles.body} hidden={collapsed || !board}
      role="region" aria-label={t('Todo 步骤')} tabIndex={0}>
      {endText && (historical
        ? <HoverPreview as="p" className={styles.notice + ' ' + styles.detailPreview} preview={endText}>{endText}</HoverPreview>
        : <p className={styles.notice}>{endText}</p>)}
      {board && <ol className={styles.list} aria-label={t('Todo 事项')}>
        {board.items.map(item => {
          const heading = <>
            <span className={styles.dot} aria-hidden="true">
              <svg viewBox="0 0 16 16"><path d="m3.5 8 3 3 6-6" pathLength="1" /></svg>
            </span>
            <span className={styles.title}>{item.title}</span>
            <small>{t(itemLabels[item.status])}</small>
            <ChevronDown className={styles.chevron} size={14} aria-hidden="true" />
          </>
          return <li key={item.id} className={styles.item} data-status={item.status}>
            <details>
              {historical ? <HoverPreview as="summary" className={styles.itemHeading}
                overflowSelector={'.' + styles.title} preview={item.title}>{heading}</HoverPreview>
                : <summary className={styles.itemHeading}>{heading}</summary>}
              <div className={styles.itemDetails}>
                {item.reason && (historical
                  ? <HoverPreview as="p" className={styles.detailPreview} preview={item.reason}>{item.reason}</HoverPreview>
                  : <p>{item.reason}</p>)}
                {item.evidence.length > 0 ? <>
                  <strong>{t('验收证据')}</strong>
                  <ul>
                    {item.evidence.map(proof => <li key={proof.check}>
                      <strong>{proof.check}</strong> · Shell · {t('退出码')} {proof.exit_code}
                      <code title={proof.execution_id}>#{proof.seq} · {proof.call_id}</code>
                    </li>)}
                  </ul>
                </> : !item.reason && <p>{t(board.mode === 'assisted' && item.status === 'completed'
                  ? '已标记完成，未做客观验收'
                  : '暂无验收证据')}</p>}
              </div>
            </details>
          </li>
        })}
      </ol>}
    </div>
  </section>
}
