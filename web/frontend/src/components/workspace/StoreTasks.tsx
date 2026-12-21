import { manualRefresh } from '../../reference/shared.js'
import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { RotateCcw, Square, Trash2 } from 'lucide-react'
import { t, useLanguage } from '../../i18n'
import * as api from '../../market/api'
import { InstallDialog } from '../../market/InstallDialog'
import { actionLabels } from '../../market/shared'
import { KemoIcon } from '../KemoIcon'
import { openWorkspaceAgentTask } from '../../store/workspace'
import { GlobalConfirmDialog } from '../GlobalConfirmDialog'
import { formatDateTime } from '../ModuleUi'
import { agentStatus } from './agentStatus'
import styles from './Workspace.module.css'

const stages: Record<string, string> = {
  environment: '检查环境', download: '下载依赖', verify: '校验摘要', extract: '解压程序',
  build: '构建组件', configure: '写入配置', start: '启动服务', healthcheck: '健康检查',
}
const phases: Record<string, string> = {
  deploying: '部署中', installed_setup_failed: '已安装，部署失败', installed_setup_unknown: '已安装，部署待核对',
  installed_setup_cancelled: '已安装，部署已取消', queued: '排队中', preparing: '准备执行', installing: '安装中', verifying: '校验结果', succeeded: '已完成',
  failed: '失败', rolled_back: '已回滚', rollback_failed: '回滚失败', cancelling: '取消收尾中',
  cancelled: '已取消', interrupted_unknown: '中断，结果未知', blocked: '受阻',
}

type Confirmation = { action: 'clearSucceeded' } | { task: api.Task; action: 'cancel' | 'retry' | 'clear' }
const confirmations = {
  clearSucceeded: ['清除成功记录？', '仅清除任务列表中的成功记录，不会卸载能力或删除执行详情。', Trash2],
  clear: ['清除这条任务记录？', '仅从任务列表移除，保留安装状态和执行详情。', Trash2],
  retry: ['重试安装任务？', '仅重试明确未执行或已回滚的任务。', RotateCcw],
  cancel: ['取消安装任务？', '请求取消不等于撤销已经写入的内容。', Square],
} as const

export function StoreTasks({ user, active }: { user: string; active: boolean }) {
  useLanguage()
  const client = useQueryClient()
  const query = useQuery({
    queryKey: api.tasksKey(user), queryFn: ({ signal }) => api.getTasks(user, signal),
    enabled: active && !!user, refetchInterval: query => active && query.state.status !== 'error' ? 2000 : false,
    retry: false,
  })
  const [pending, setPending] = useState(false)
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null)
  const [preview, setPreview] = useState<api.Preview | null>(null)
  const [previewing, setPreviewing] = useState(false)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState<unknown>(null)
  const ask = (value: Confirmation) => { setError(null); setNotice(''); setConfirmation(value) }
  const control = async () => {
    if (!confirmation || pending || previewing) return
    setPending(true); setError(null)
    try {
      const { action } = confirmation
      if (action === 'clearSucceeded') await api.clearSuccessfulTasks(user)
      else if (action === 'clear') await api.clearTask(user, confirmation.task.store_task_id)
      else await api.taskAction(user, confirmation.task.store_task_id, action)
      if (action === 'clear' || action === 'clearSucceeded') setNotice('任务记录已清除。')
      else if (action === 'retry') setNotice('已加入安装队列，可查看实时进度。')
      setConfirmation(null)
      await query.refetch()
    } catch (cause) { setError(cause) }
    finally { setPending(false) }
  }
  const reconfirm = async (task: api.Task) => {
    if (pending || previewing) return
    setPreviewing(true); setError(null); setNotice('')
    try { setPreview(await api.previewRetry(user, task.store_task_id)) }
    catch (cause) { setError(cause) }
    finally { setPreviewing(false) }
  }
  const [title, description, ConfirmIcon] = confirmations[confirmation?.action || 'clear']
  return <>
    <div className={styles.toolbar}><KemoIcon name="packageCheck" /><strong>{t('能力安装任务')}</strong>
      <div className={styles.storeTaskToolbarActions}>
        {query.data?.has_successful_records && <button type="button" className={styles.button} disabled={pending || previewing}
          onClick={() => ask({ action: 'clearSucceeded' })}><Trash2 size={14} />{t('清除成功记录')}</button>}
        <button type="button" className={styles.icon} aria-label={t('刷新任务')} title={t('刷新任务')}
          disabled={query.isFetching} onClick={() => void manualRefresh(() => query.refetch())}><KemoIcon name="refresh" size={15} /></button>
      </div>
    </div>
    <p className={styles.hint}>{t('跨对话查看当前用户的安装、更新与卸载。关闭标签不会停止任务。')}</p>
    {notice && <div className={styles.notice} role="status">{t(notice)}</div>}
    {!confirmation && error != null && <div className={styles.notice} role="alert">{api.marketError(error)}</div>}
    {query.isError && <div className={styles.notice} role="alert">{api.marketError(query.error)}</div>}
    {active && query.isPending && <p className={styles.hint} role="status">{t('正在读取任务…')}</p>}
    {query.isSuccess && query.data.tasks.length === 0 && <div className={styles.empty}><KemoIcon name="packageCheck" size={24} />{t('暂无安装任务')}</div>}
    <div className={styles.list}>
      {query.data?.tasks.map(task => {
        const status = phases[task.status]
        const progress = [
          task.queue_position != null ? t('排队位置：{position}', { position: task.queue_position }) : null,
          task.execution_live && task.execution_status ? agentStatus(task.execution_status) : null,
          task.active_tool,
          task.setup_evidence ? t('健康检查通过') + ' · v' + task.setup_evidence.version : null,
          task.setup_stage ? t(stages[task.setup_stage] ?? task.setup_stage) : null,
          task.runtime_status === 'waiting_login' ? t('等待用户登录') : null,
          task.setup_status === 'pending' ? t('文件已安装，等待部署') : null,
          task.restart_required ? t('需要重启') : null,
          task.error_code,
        ].filter(Boolean).join(' · ')
        const disabled = pending || previewing
        return <article className={styles.storeTaskCard} key={task.store_task_id}>
          <div className={styles.storeTaskText}>
            <div className={styles.agentHeading}>
              <h3>{task.name || task.package_id}</h3><span className={styles.badge} data-active={!!task.execution_live}>{status ? t(status) : task.status}</span>
            </div>
            <p className={styles.storeTaskMeta}>
              {t(actionLabels[task.action])}{task.from_version && ` · v${task.from_version}`}
              {task.to_version && `${task.from_version ? ' → ' : ' · '}v${task.to_version}`} · {formatDateTime(task.created_at)}
            </p>
            {progress && <p className={styles.storeTaskMeta}>{progress}</p>}
            {task.status.startsWith('installed_setup_') && <p className={styles.storeTaskMeta}>
              {t('组件已保留，请在能力市场「已安装」核对后继续部署。')}</p>}
            {task.retry_requires_confirmation && <p className={styles.storeTaskMeta}>{t('不会复用上次的问卷答案。')}</p>}
          </div>
          <div className={styles.storeTaskActions}>
            {task.agent_task_id && task.source === 'store' && task.session_id &&
              <button type="button" className={styles.button} onClick={() => openWorkspaceAgentTask(user, {
                id: task.agent_task_id!, agent: task.agent_name, source: 'store', session_id: task.session_id!,
              })}>{t('查看执行')}</button>}
            {task.can_cancel && <button type="button" className={styles.button} disabled={disabled}
              onClick={() => ask({ task, action: 'cancel' })}>{t('取消')}</button>}
            {task.can_retry && <button type="button" className={styles.button} disabled={disabled}
              onClick={() => ask({ task, action: 'retry' })}>{t('重试')}</button>}
            {task.retry_requires_confirmation && <button type="button" className={styles.button} disabled={disabled}
              onClick={() => void reconfirm(task)}>{t('重新预览')}</button>}
            {task.can_clear && <button type="button" className={styles.button} disabled={disabled}
              onClick={() => ask({ task, action: 'clear' })}><Trash2 size={13} />{t('清除记录')}</button>}
          </div>
        </article>
      })}
    </div>
    <GlobalConfirmDialog open={active && !!confirmation} title={t(title)} description={t(description)}
      detail={confirmation && 'task' in confirmation ? confirmation.task.name || confirmation.task.package_id : undefined}
      icon={<ConfirmIcon size={17} />} pending={pending} confirmLabel={t('确认')}
      error={error != null ? api.marketError(error) : undefined}
      onCancel={() => { setConfirmation(null); setError(null) }} onConfirm={() => void control()} />
    {active && preview && <InstallDialog key={preview.preview_id} user={user} preview={preview} onClose={() => setPreview(null)}
      onQueued={() => {
        setPreview(null); setNotice('已加入安装队列，可查看实时进度。')
        void client.invalidateQueries({ queryKey: api.marketKey(user) })
      }} />}
  </>
}
