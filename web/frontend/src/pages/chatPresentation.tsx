import { t as tr, useLanguage } from '../i18n'
import { memo, useEffect, useState } from 'react'
import { BrainCircuit, Download, File as FileIcon, FileX2, Image as ImageIcon, ListChecks, Music2, PanelRight, Trash2, UserRound, Video, X } from 'lucide-react'
import { getUserArtifactUrl, getUserAttachmentThumbnailUrl, getUserFileDownloadUrl, getUserFilePreviewUrl } from '../api/client'
import { formatBytes, formatDateTime, statusLabel } from '../components/ModuleUi'
import type { ScheduledTaskItem, SenseDataItem } from '../components/RecentActivityCard'
import { KemoIcon } from '../components/KemoIcon'
import type { ChatItem, CronTaskSummary, InputAttachment, MediaArtifact, PlanSummary, SenseSourceSummary } from '../types/api'
import type { PendingUploadedFile } from '../store/chatDrafts'
import { openWorkspacePath } from '../store/workspace'

export function UserMessageAvatar({ avatarUrl, user }: { avatarUrl?: string; user?: string }) {
  useLanguage()
  const [avatarFailed, setAvatarFailed] = useState(false)

  useEffect(() => setAvatarFailed(false), [avatarUrl])

  return (
    <div className="msg-avatar user-message-avatar" role="img" aria-label={`${user || tr('用户')}头像`} title={user || tr('用户')}>
      {avatarUrl && !avatarFailed
        ? <img src={avatarUrl} alt="" onError={() => setAvatarFailed(true)} />
        : <UserRound size={26} />}
    </div>
  )
}

export function mediaArtifactUrl(user: string, artifact: MediaArtifact) {
  return /^[a-f0-9]{64}$/i.test(artifact.checksum_sha256) && artifact.size > 0
    ? getUserArtifactUrl(user, artifact.checksum_sha256.toLowerCase(), artifact.path, artifact.size)
    : getUserFileDownloadUrl(user, 'download', artifact.path)
}

export const MediaArtifactCard = memo(function MediaArtifactCard({ user, artifact }: { user: string; artifact: MediaArtifact }) {
  useLanguage()
  const url = mediaArtifactUrl(user, artifact)
  return (
    <article className={`media-artifact media-artifact-${artifact.type}`}>
      {artifact.type === 'image' ? <img src={url} alt={artifact.name} loading="lazy" /> : null}
      {artifact.type === 'audio' ? <audio src={url} controls preload="metadata" /> : null}
      {artifact.type === 'video' ? <video src={url} controls preload="metadata" /> : null}
      <div className="media-artifact-meta">
        <span><strong>{artifact.name}</strong><small>{artifact.mime_type} · {formatBytes(artifact.size)}</small></span>
        <button className="btn btn-ghost btn-sm" onClick={() => openWorkspacePath(user, 'download', artifact.path, artifact.name, artifact.size)} aria-label={`${tr('在工作面板打开')} ${artifact.name}`}><PanelRight size={14} />{tr('预览')}</button>
        <a href={url} download={artifact.name}><Download size={14} />{tr("下载")}</a>
      </div>
    </article>
  )
})

function sameAttachment(left: InputAttachment, right: InputAttachment) {
  return left === right || (
    left.asset_id === right.asset_id && left.name === right.name
    && left.media_kind === right.media_kind && left.mime_type === right.mime_type
    && left.size === right.size && left.checksum_sha256 === right.checksum_sha256
    && left.scope === right.scope && left.relative_path === right.relative_path
    && left.available === right.available
  )
}

export function userAttachmentThumbnailUrl(user: string, attachment: InputAttachment) {
  return attachment.media_kind === 'image' && attachment.checksum_sha256
    ? getUserAttachmentThumbnailUrl(user, attachment.checksum_sha256, attachment.relative_path)
    : ''
}

export const UserAttachmentCard = memo(function UserAttachmentCard({ user, attachment }: { user: string; attachment: InputAttachment }) {
  useLanguage()
  const [unavailable, setUnavailable] = useState(!attachment.available)
  const [thumbnailFailed, setThumbnailFailed] = useState(false)
  const downloadable = attachment.scope === 'file_upload' && Boolean(attachment.relative_path) && !unavailable
  const url = downloadable
    ? getUserFileDownloadUrl(user, 'file_upload', attachment.relative_path)
    : ''
  const image = attachment.media_kind === 'image'
  const thumbnailUrl = userAttachmentThumbnailUrl(user, attachment)

  useEffect(() => {
    setUnavailable(!attachment.available)
    setThumbnailFailed(false)
  }, [attachment.asset_id, attachment.available, attachment.relative_path, attachment.checksum_sha256])

  const download = async () => {
    if (!url) return
    try {
      const response = await fetch(url, { credentials: 'same-origin' })
      if (!response.ok) {
        setUnavailable(true)
        return
      }
      const blobUrl = URL.createObjectURL(await response.blob())
      const anchor = document.createElement('a')
      anchor.href = blobUrl
      anchor.download = attachment.name
      anchor.click()
      window.setTimeout(() => URL.revokeObjectURL(blobUrl), 0)
    } catch {
      setUnavailable(true)
    }
  }

  const typeIcon = attachment.media_kind === 'audio'
    ? <Music2 size={20} />
    : attachment.media_kind === 'video'
      ? <Video size={20} />
      : image
        ? <ImageIcon size={20} />
        : <FileIcon size={20} />
  return (
    <article className={`user-attachment-card ${attachment.media_kind}${unavailable ? ' unavailable' : ''}`} aria-label={`${unavailable ? '已清理附件' : '附件'}：${attachment.name}`}>
      {thumbnailUrl && !thumbnailFailed ? (
        <span className="user-attachment-thumb">
          <img src={thumbnailUrl} alt={attachment.name} loading="lazy" onError={() => setThumbnailFailed(true)} />
        </span>
      ) : (
        <span role="img" className={`user-attachment-icon ${attachment.media_kind}`} aria-label={`${attachment.media_kind === 'audio' ? '音频' : attachment.media_kind === 'video' ? '视频' : image ? '图片' : tr('文件')}缩略图`}>
          {unavailable && !image ? <FileX2 size={20} /> : typeIcon}
        </span>
      )}
      <span className="user-attachment-copy">
        <strong title={attachment.name}>{attachment.name}</strong>
        <small>{unavailable ? `源文件已清理 · ${attachment.mime_type}` : `${attachment.mime_type} · ${formatBytes(attachment.size)}`}</small>
      </span>
      {downloadable ? <button type="button" onClick={() => { void download() }} aria-label={`下载附件 ${attachment.name}`}><KemoIcon name="download" size={14} />{tr("下载")}</button> : null}
      {downloadable ? <button type="button" onClick={() => openWorkspacePath(user, 'file_upload', attachment.relative_path, attachment.name, attachment.size)} aria-label={`${tr('在工作面板打开')} ${attachment.name}`}><KemoIcon name="panelRight" size={14} />{tr('预览')}</button> : null}
    </article>
  )
}, (previous, next) => previous.user === next.user && sameAttachment(previous.attachment, next.attachment))

export function PendingAttachmentCard({
  user,
  file,
  onRemove,
  disabled,
}: {
  user: string
  disabled?: boolean
  file: PendingUploadedFile
  onRemove: () => void
}) {
  useLanguage()
  const [previewFailed, setPreviewFailed] = useState(false)
  const image = file.mediaKind === 'image' || file.mimeType?.startsWith('image/')
  const mediaKind = file.mediaKind || (image ? 'image' : 'file')
  const previewUrl = image && !file.unavailable ? getUserFilePreviewUrl(user, 'file_upload', file.path) : ''
  const thumbnailUrl = image && file.checksumSha256
    ? getUserAttachmentThumbnailUrl(user, file.checksumSha256, file.path)
    : previewUrl
  const typeIcon = mediaKind === 'audio'
    ? <Music2 size={22} />
    : mediaKind === 'video'
      ? <Video size={22} />
      : image
        ? <ImageIcon size={22} />
        : <FileIcon size={22} />

  useEffect(() => {
    setPreviewFailed(false)
  }, [file.path])

  return (
    <article className={`pending-attachment-card${image ? ' image' : ' file'}`} role="listitem" aria-label={`待发送附件：${file.name}`} title={file.name}>
      {file.unavailable ? (
        <span className="pending-attachment-unavailable" role="alert">
          <FileX2 size={16} />{tr('附件不可用，请移除或重新上传。')}
        </span>
      ) : image && !previewFailed ? (
        <span className="pending-attachment-preview-shell">
          <a className="pending-attachment-preview" href={previewUrl} target="_blank" rel="noreferrer" aria-label={`预览图片 ${file.name}`}>
            <img src={thumbnailUrl} alt={file.name} onError={() => setPreviewFailed(true)} />
          </a>
        </span>
      ) : (
        <span role="img" className={`pending-attachment-file-icon ${mediaKind}`} aria-label={`${mediaKind === 'audio' ? '音频' : mediaKind === 'video' ? '视频' : image ? '图片' : tr('文件')}缩略图`}>
          {typeIcon}
        </span>
      )}
      <span className="pending-attachment-name" title={file.name}>{file.name}</span>
      <button type="button" className="pending-attachment-remove" disabled={disabled} onClick={onRemove} aria-label={`取消引用 ${file.name}`} title="取消本次引用">
        <X size={15} />
      </button>
    </article>
  )
}

export function PendingAttachmentTray({
  user,
  files,
  onRemove,
  disabled,
}: {
  user: string
  disabled?: boolean
  files: PendingUploadedFile[]
  onRemove: (index: number) => void
}) {
  useLanguage()
  return (
    <div className="pending-attachment-tray" role="list" aria-label="待发送附件">
      {files.map((file, index) => (
        <PendingAttachmentCard
          key={`${file.path}:${index}`}
          user={user}
          file={file}
          disabled={disabled}
          onRemove={() => onRemove(index)}
        />
      ))}
    </div>
  )
}

export function greetingLabel() {
  const hour = new Date().getHours()
  if (hour < 6) return tr('夜深了')
  if (hour < 12) return tr('上午好')
  if (hour < 18) return tr('下午好')
  return tr('晚上好')
}

export const TaskPlanRecord = memo(function TaskPlanRecord({ plan, docked, onOpen }: { plan: PlanSummary; docked: boolean; onOpen: (plan: PlanSummary) => void }) {
  useLanguage()
  return (
    <article className="task-plan-record" aria-label={`已创建任务计划：${plan.title}`}>
      <span className="task-plan-record-icon"><ListChecks size={17} /></span>
      <span className="task-plan-record-copy">
        <small>{tr("已创建任务计划")}</small>
        <strong>{plan.title}</strong>
      </span>
      <span className={`task-plan-record-status status-${plan.status}`}>{statusLabel(plan.status)}</span>
      <span className="task-plan-record-progress">{plan.progress.completed}/{plan.progress.total}</span>
      <button type="button" onClick={() => onOpen(plan)}>{docked ? tr('查看当前计划') : tr('任务中枢')}</button>
    </article>
  )
})

function cronScheduleLabel(task: CronTaskSummary) {
  if (task.type === 'daily') return `每天 ${task.time || '—'}`
  if (task.type === 'once') return `单次 · ${formatDateTime(task.next_run_at)}`
  if (task.type === 'recurring') {
    const seconds = Number(task.interval_seconds || 0)
    return seconds >= 3600 ? `每 ${Math.round(seconds / 3600)} 小时` : `每 ${Math.max(1, Math.round(seconds / 60))} 分钟`
  }
  return tr('未配置调度')
}

function senseIconFor(source: SenseSourceSummary): SenseDataItem['icon'] {
  const text = `${source.name} ${source.display_name}`.toLowerCase()
  if (text.includes('温度') || text.includes('temperature')) return 'temperature'
  if (text.includes('湿度') || text.includes('humidity')) return 'humidity'
  if (text.includes('天气') || text.includes('weather')) return 'weather'
  return 'radio'
}

export type GuidanceItem = Extract<ChatItem, { kind: 'guidance' }>
export type GuidanceDisplayItem = GuidanceItem | {
  id: string
  kind: 'guidance'
  content: string
  guidanceId?: string
  attachments?: InputAttachment[]
  status: 'next_turn' | 'next_turn_error'
}

export function guidanceTitleLabel(item: GuidanceDisplayItem) {
  if (item.status === 'queued' && item.mode === 'background') return tr('延迟引导')
  return item.status === 'queued' || item.status === 'submitting'
    ? tr('引导中')
    : item.status === 'next_turn'
      ? tr('已排队到下一轮')
      : item.status === 'next_turn_error'
        ? tr('自动发送失败')
        : item.status === 'not_applied'
          ? tr('本轮未生效')
          : item.status === 'error'
            ? tr('引导失败')
            : tr('引导成功')
}

export function guidanceDetailLabel(item: GuidanceDisplayItem) {
  return item.status === 'queued'
    ? tr('等待智能体到达下一个安全边界')
    : item.status === 'next_turn'
      ? tr('本轮结束后将自动作为新的用户消息发送')
      : item.status === 'next_turn_error'
        ? tr('消息仍已保留，可以重新发送')
        : item.status === 'accepted'
          ? tr('智能体已读取该引导并继续运行')
          : item.status === 'completed'
            ? tr('本轮运行已采用此引导')
            : item.status === 'not_applied'
              ? tr('本轮结束前未进入下一次模型请求')
              : tr('引导未能提交到当前运行')
}

export const GuidanceMessage = memo(function GuidanceMessage({ user, item, placement, onRetry, onCancel }: { user: string; item: GuidanceDisplayItem; placement: 'current' | 'completed'; onRetry?: () => void; onCancel?: () => void }) {
  useLanguage()
  const title = guidanceTitleLabel(item)
  const detail = guidanceDetailLabel(item)
  const waiting = item.status === 'queued' && item.mode === 'background'
  return <article className={`guidance-message guidance-${placement} ${item.status}`} data-guidance-status={item.status}>
    {placement === 'current' ? <span className="sr-only">{!waiting && (item.status === 'queued' || item.status === 'submitting') ? tr('正在引导') : title}</span> : null}
    {placement === 'current' && waiting ? <small>{tr('已排队，等当前工具完成后引导')}</small> : null}
    {placement === 'completed' ? <div className="guidance-meta">
      <small>{detail}</small>
      <span className="guidance-title"><i aria-hidden="true" />{title}</span>
    </div> : null}
    {item.content ? <div className="guidance-content"><strong>{item.content}</strong></div> : null}
    {item.attachments?.length ? <div className="user-attachment-list guidance-attachment-list">
      {item.attachments.map((attachment, index) => (
        <UserAttachmentCard key={attachment.asset_id || `${attachment.name}_${index}`} user={user} attachment={attachment} />
      ))}
    </div> : null}
    {onRetry || onCancel ? <div className="guidance-actions">
      {onCancel ? <button type="button" className="guidance-cancel" onClick={onCancel}>{tr("取消")}</button> : null}
      {onRetry ? <button type="button" className="guidance-retry" onClick={onRetry}>{tr("重新发送")}</button> : null}
    </div> : null}
  </article>
}, (previous, next) => {
  if (previous.user !== next.user || previous.placement !== next.placement
    || previous.onRetry !== next.onRetry || previous.onCancel !== next.onCancel) return false
  const left = previous.item
  const right = next.item
  if (left === right) return true
  const leftAttachments = left.attachments || []
  const rightAttachments = right.attachments || []
  return left.id === right.id && left.content === right.content
    && left.status === right.status && left.guidanceId === right.guidanceId
    && (left.status !== 'queued' || right.status !== 'queued' || left.mode === right.mode)
    && leftAttachments.length === rightAttachments.length
    && leftAttachments.every((attachment, index) => sameAttachment(attachment, rightAttachments[index]))
})

export function ContextCompressionBubble({ item }: { item: Extract<ChatItem, { kind: 'context_compression' }> }) {
  useLanguage()
  const failed = item.status === 'failed'
  const ready = item.status === 'ready'
  const title = failed ? tr('对话压缩失败') : ready ? tr('对话上下文已压缩') : tr('正在压缩对话上下文')
  const detail = item.absorbedCards > 0
    ? `已整理 ${item.absorbedCards} 张历史卡片，历史 Token ${item.historyTokensBefore} → ${item.historyTokensAfter}`
    : tr('正在生成历史摘要')
  return (
    <article className={`context-compression-bubble ${item.status}`} role="status" aria-live="polite">
      <span className="context-compression-icon"><BrainCircuit size={16} /></span>
      <span><strong>{title}</strong><small>{detail}</small></span>
      <i aria-hidden="true" />
    </article>
  )
}

export function buildScheduledTaskItems(tasks: CronTaskSummary[]): ScheduledTaskItem[] {
  const supportedStatuses = new Set<ScheduledTaskItem['status']>(['enabled', 'running', 'paused', 'failed', 'timed_out', 'cancelled', 'disabled'])
  const terminalStatuses = new Set(['completed', 'cancelled', 'disabled'])
  return [...tasks]
    .filter((task) => task.user_defined && !terminalStatuses.has(task.status))
    .sort((left, right) => (left.next_run_at || left.created_at).localeCompare(right.next_run_at || right.created_at))
    .map((task) => ({
      id: task.task_id,
      title: task.title,
      schedule: cronScheduleLabel(task),
      nextRun: formatDateTime(task.next_run_at),
      status: supportedStatuses.has(task.status as ScheduledTaskItem['status']) ? task.status as ScheduledTaskItem['status'] : 'disabled',
      icon: task.type === 'daily' ? 'calendar' : task.type === 'recurring' ? 'alarm' : 'clipboard',
    }))
}

export function formatSenseUpdateInterval(value: unknown) {
  const seconds = Number(value)
  if (!Number.isInteger(seconds) || seconds < 1) return ''
  if (seconds % 3600 === 0) return `每 ${seconds / 3600} 小时`
  if (seconds % 60 === 0) return `每 ${seconds / 60} 分钟`
  return `每 ${seconds} 秒`
}

export function buildSenseDataItems(sources: SenseSourceSummary[]): SenseDataItem[] {
  return [...sources]
    .filter((source) => source.active_for_main_agent && source.status === 'active' && source.injected_items > 0)
    .sort((left, right) => (right.updated_at || 0) - (left.updated_at || 0))
    .map((source) => ({
      id: source.id,
      name: source.display_name || source.name,
      value: source.value_preview,
      updateInterval: formatSenseUpdateInterval(source.update_interval_seconds) || source.update_interval,
      updatedAt: formatDateTime(source.recent_update || source.updated_at),
      injected: true,
      icon: senseIconFor(source),
    }))
}
