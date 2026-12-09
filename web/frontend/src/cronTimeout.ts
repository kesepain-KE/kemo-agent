import type { CronTaskSummary } from './types/api'

export const MAX_CRON_TIMEOUT_SECONDS = 86400
export const CRON_TIMEOUT_ERROR = '执行时限必须是 1–86400 秒的整数'

type TimeoutSettings = Pick<CronTaskSummary, 'timeout' | 'no_timeout'>
export type CronTimeoutMode = 'inherit' | 'custom' | 'unlimited'

export function cronTimeoutMode(task?: TimeoutSettings | null): CronTimeoutMode {
  return task?.no_timeout ? 'unlimited' : task?.timeout != null ? 'custom' : 'inherit'
}

export function cronTimeoutPatch(mode: CronTimeoutMode, seconds: string, task?: TimeoutSettings | null) {
  if (mode === 'custom') {
    const value = Number(seconds)
    if (!Number.isInteger(value) || value < 1 || value > MAX_CRON_TIMEOUT_SECONDS) return null
    return task?.timeout === value ? {} : { timeout: value }
  }
  if (mode === 'unlimited') return task?.no_timeout ? {} : { no_timeout: true }
  return cronTimeoutMode(task) === 'inherit' ? {} : { clear_timeout: true }
}
