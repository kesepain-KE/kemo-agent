import { t as tr } from '../i18n'

export const STATUS_TONE: Record<string, string> = {
  completed: 'success', success: 'success', enabled: 'success', active: 'success',
  healthy: 'success', valid: 'success', connected: 'success', approved: 'success', saved: 'success', configured: 'success',
  unhealthy: 'danger', missing: 'danger', check_failed: 'danger',
  warning: 'warning', disconnected: 'warning', not_connected: 'warning',
  running: 'accent', processing: 'accent', queued: 'info', pending: 'info',
  failed: 'danger', error: 'danger', invalid: 'danger', exhausted: 'danger',
  cancelled: 'neutral', timed_out: 'warning', paused: 'warning', retry_wait: 'warning', stopping: 'warning',
  skipped: 'neutral', none: 'neutral', waiting: 'warning', partial: 'warning', limited: 'warning',
}

export function statusTone(status: string) { return Object.hasOwn(STATUS_TONE, status) ? STATUS_TONE[status] : 'neutral' }

export const STATUS_TEXT: Record<string, string> = {
  skipped: '已跳过', saved: '已保存', registered: '已注册', not_connected: '未连接', configured: '已配置',
  open: '进行中', closed: '已归档',
  pending: '待处理', approved: '已批准', running: '执行中', completed: '已完成',
  failed: '失败', cancelled: '已取消', timed_out: '超时停止', paused: '已暂停', stopping: '停止中',
  queued: '排队中', processing: '处理中', retry_wait: '等待重试', exhausted: '重试耗尽',
  partial: '部分完成', limited: '受限结束',
  none: '未开始', idle: '空闲', enabled: '已启用', disabled: '已停用',
  healthy: '正常', unhealthy: '异常', active: '启用', filtered: '已过滤', invalid: '无效',
  success: '成功', error: '错误', never: '从未执行',
  up_to_date: '已是最新', update_available: '有新版本', local_newer: '本地较新', check_failed: '检查失败',
  valid: '有效', untracked: '未跟踪', empty: '空', connected: '已连接', disconnected: '未连接',
  stopped: '已停止', accepted_current_run: '已接收', queued_next_turn: '下一轮',
}

export function statusText(s: string) { return Object.hasOwn(STATUS_TEXT, s) ? tr(STATUS_TEXT[s]) : s || '—' }
