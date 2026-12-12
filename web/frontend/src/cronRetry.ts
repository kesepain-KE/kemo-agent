import type { CronRetryPolicy } from './types/api/taskTypes'

export const cronRetryNumbers = [
  ['retry_max_retries', '最大重试次数', 0, 10],
  ['retry_initial_seconds', '首次重试间隔（秒）', 1, 3600],
  ['retry_max_seconds', '最大重试间隔（秒）', 1, 86400],
] as const

export const CRON_RETRY_NOTICE = '重试会重新执行任务，可能重复产生副作用。'

const defaults: CronRetryPolicy = {
  retry_max_retries: 0,
  retry_initial_seconds: 60,
  retry_max_seconds: 900,
  retry_on_timeout: false,
}

type RetryNumber = typeof cronRetryNumbers[number][0]
export type CronRetryDraft = Record<RetryNumber, string> & { retry_on_timeout: boolean }

export function cronRetryDraft(task?: Partial<CronRetryPolicy> | null): CronRetryDraft {
  return {
    retry_max_retries: String(task?.retry_max_retries ?? defaults.retry_max_retries),
    retry_initial_seconds: String(task?.retry_initial_seconds ?? defaults.retry_initial_seconds),
    retry_max_seconds: String(task?.retry_max_seconds ?? defaults.retry_max_seconds),
    retry_on_timeout: task?.retry_on_timeout ?? defaults.retry_on_timeout,
  }
}

export function cronRetryPatch(draft: CronRetryDraft, task?: Partial<CronRetryPolicy> | null): Partial<CronRetryPolicy> | string {
  const count = Number(draft.retry_max_retries)
  const patch: Partial<CronRetryPolicy> = {}
  const fields = count === 0 ? cronRetryNumbers.slice(0, 1) : cronRetryNumbers
  for (const [key, , min, max] of fields) {
    const value = Number(draft[key])
    if (!draft[key].trim() || !Number.isInteger(value) || value < min || value > max) {
      return '重试次数或间隔超出有效范围。'
    }
    if (value !== (task?.[key] ?? defaults[key])) patch[key] = value
  }
  if (count > 0) {
    if (Number(draft.retry_max_seconds) < Number(draft.retry_initial_seconds)) {
      return '最大重试间隔不能小于首次重试间隔。'
    }
    if (draft.retry_on_timeout !== (task?.retry_on_timeout ?? defaults.retry_on_timeout)) {
      patch.retry_on_timeout = draft.retry_on_timeout
    }
  }
  return patch
}
