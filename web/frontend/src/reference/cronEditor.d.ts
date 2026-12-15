import type { CronTaskSummary } from '../types/api'

export function openCronDialog(task: CronTaskSummary | null, options: {
  reenable: boolean
  onClose: () => void
  onSave: (payload: Record<string, unknown>) => Promise<void>
}): { overlay: HTMLElement; close: () => void }

export const CRON_TYPE_LABEL: Record<CronTaskSummary['type'], string>
