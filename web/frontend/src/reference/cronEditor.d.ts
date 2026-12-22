import type { CronTaskSummary } from '../types/api'

interface PickerSlot {
  host: HTMLElement
  value: string
  change: (value: string) => void
}
export interface CronPickers {
  dates: Array<PickerSlot & { label: string; type: 'date' | 'datetime-local' }>
  timeoutMode: PickerSlot
}

export function openCronDialog(task: CronTaskSummary | null, options: {
  reenable: boolean
  renderPickers: (fields: CronPickers) => void
  onClose: () => void
  onSave: (payload: Record<string, unknown>) => Promise<void>
}): { overlay: HTMLElement; close: () => void }

export const CRON_TYPE_LABEL: Record<CronTaskSummary['type'], string>
