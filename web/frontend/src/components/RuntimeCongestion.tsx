import { manualRefresh } from '../reference/shared.js'
import { useQuery } from '@tanstack/react-query'
import { KemoIcon } from './KemoIcon'
import { getRuntimeStatus } from '../api/client'
import { t, useLanguage } from '../i18n'
import styles from './RuntimeCongestion.module.css'

/** Fast, bounded snapshots must not rebuild the prompt, token chart or page DOM. */
export function RuntimeCongestion({ user, sessionId }: { user: string; sessionId: string }) {
  useLanguage()
  const query = useQuery({
    queryKey: ['runtime-congestion', user, sessionId],
    queryFn: async ({ signal }) => {
      const status = await getRuntimeStatus(user, sessionId, ['congestion'], signal)
      if (!status.included_sections?.includes('congestion')) throw new Error(t('服务端未返回此分区'))
      return status.congestion
    },
    enabled: Boolean(user),
    retry: false,
    gcTime: 0,
    refetchInterval: 1500,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: true,
  })
  const cg = query.data
  const pools = cg ? [
    { name: 'Provider 请求', used: cg.provider.active_requests, max: cg.provider.max_requests,
      available: cg.provider.available_requests, waiting: cg.provider.waiting_estimate },
    { name: 'Web 聊天槽位', used: cg.web.active_chats, max: cg.web.max_chats, waiting: cg.web.pending_chats },
    { name: '消息工作线程', used: cg.message_router.active_workers, max: cg.message_router.max_workers,
      waiting: cg.message_router.queued_messages },
  ] : []
  return <section className="card card-pad" aria-label={t('拥塞与并发')}>
    <div className={styles.heading}>
      <h3 className="section-title"><KemoIcon name="status" />{t('拥塞与并发')}</h3>
      <button className="btn btn-ghost btn-sm" aria-label={t('刷新并发状态')}
        disabled={query.isFetching} aria-busy={query.isFetching} onClick={() => void manualRefresh(() => query.refetch())}><KemoIcon name="refresh" size={14} /></button>
    </div>
    {cg && <div className={styles.grid}>
      {pools.map(pool => {
        const pct = pool.max > 0 ? pool.used / pool.max * 100 : 0
        const tone = pct > 80 ? 'var(--danger)' : pct > 55 ? 'var(--warning)' : 'var(--meter-start)'
        return <div className={styles.pool} key={pool.name} role="group" aria-label={t(pool.name)}>
          <div className={styles.title}><strong>{t(pool.name)}</strong><span>
            <span className={styles.bars} aria-hidden="true" style={{ color: tone }}>
              {[0, 20, 40, 60, 80].map((level, i) => <i key={level} data-lit={pct > level}
                style={{ height: 4 + 2 * i, transitionDelay: 35 * i + 'ms' }} />)}
            </span>{pool.used} / {pool.max}</span></div>
          <div className="progress-track" role="progressbar" aria-label={t(pool.name)}
            aria-valuemin={0} aria-valuemax={pool.max} aria-valuenow={pool.used}>
            <div className="progress-fill" style={{ width: `${Math.min(100, Math.max(0, pct))}%`,
              background: tone }} />
          </div>
          <div className={styles.foot}><span>{t('占用')} {pct.toFixed(0)}%</span>
            {pool.available != null && <span>{t('可用')} {pool.available}</span>}
            <span>{t('排队')} {pool.waiting}</span>
          </div>
        </div>
      })}
    </div>}
    <p className={styles.hint}>{t('Provider 请求池仅统计模型请求，工具执行期间不占用。')}</p>
    {query.isPending && <p role="status">{t('正在读取真实数据…')}</p>}
    {query.isError && <p className={styles.error} role="status">{cg ? t('刷新失败，当前显示上次成功读取的数据。') : query.error.message}</p>}
  </section>
}
