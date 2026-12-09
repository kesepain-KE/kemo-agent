import { createPortal } from 'react-dom'
import { t } from '../i18n'
import { KemoIcon } from '../reference/ReferenceIcon'

export function SystemRestartConfirmation({ force = false, onClose, onConfirm }: {
  force?: boolean; onClose: () => void; onConfirm: () => void
}) {
  return createPortal(<div className="settings-restart-confirm-layer" onMouseDown={event => {
    if (event.target === event.currentTarget) onClose()
  }}>
    <section className={`settings-restart-confirm ${force ? 'force' : ''}`} role="alertdialog" aria-modal="true"
      aria-label={t(force ? '确认强制重启智能体' : '确认重启智能体')}>
      <span className="settings-restart-confirm-icon"><KemoIcon name="alert" size={23} className="ki-on-show" /></span>
      <span className="settings-restart-confirm-copy">
        <strong>{t(force ? '您确定要强制重启吗？' : '您确定要重启吗？')}</strong>
        <small>{t(force
          ? '后端仍报告存在运行中的对话。强制重启将绕过运行状态检查，未完成的回复或任务可能会被中断。'
          : '智能体在执行任务时重启可能会出现故障。请先确认当前任务已经结束，并保存尚未提交的配置。')}</small>
        <small>{t('重启期间网页会短暂断开，服务恢复后将自动刷新。')}</small>
      </span>
      <span className="settings-restart-confirm-actions">
        <button type="button" onClick={onClose}>{t('取消')}</button>
        <button type="button" className="confirm" onClick={onConfirm}>{t(force ? '确认强制重启' : '确认重启')}</button>
      </span>
    </section>
  </div>, document.body)
}
