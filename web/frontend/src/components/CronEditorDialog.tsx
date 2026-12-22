import { useEffect, useState } from 'react'
import { createPortal } from 'react-dom'
import { SpringSelect } from './SpringSelect'
import { SpringDateInput } from './SpringDateInput'
import { useQueryClient } from '@tanstack/react-query'
import { createCron, getCron, updateCron } from '../api/client'
import { t as tr } from '../i18n'
import { openCronDialog, type CronPickers } from '../reference/cronEditor.js'
import { toast } from '../reference/runtime.js'
import type { CronTaskSummary } from '../types/api'

export function CronEditorDialog({ user, taskId, reenable, onClose, onSaved }: {
  user: string
  taskId?: string
  reenable: boolean
  onClose: () => void
  onSaved: () => void
}) {
  const client = useQueryClient()
  const [pickers, setPickers] = useState<CronPickers>()
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    let dialog: ReturnType<typeof openCronDialog> | undefined

    const open = (task: CronTaskSummary | null) => {
      if (signal.aborted) return
      dialog = openCronDialog(task, {
        reenable,
        renderPickers: setPickers,
        onClose: () => { if (!signal.aborted) onClose() },
        onSave: async payload => {
          if (taskId) await updateCron(user, taskId, payload)
          else await createCron(user, payload)
          void client.invalidateQueries({ queryKey: ['reference-page', '/tasks', user] })
          void client.invalidateQueries({ queryKey: ['tasks', user] })
          if (!signal.aborted) {
            onSaved()
            toast(taskId ? tr('定时任务已更新') : tr('定时任务已创建'), { kind: 'success' })
          }
        },
      })
    }

    if (taskId) {
      void getCron(user, taskId, signal).then(result => open(result.cron_task), error => {
        if (signal.aborted) return
        toast(error instanceof Error ? error.message : tr('读取失败'), { kind: 'error' })
        onClose()
      })
    } else open(null)

    return () => {
      controller.abort()
      if (dialog?.overlay.isConnected) dialog.close()
    }
  }, [client, user, taskId, reenable, onClose, onSaved])
  if (!pickers) return null
  const { dates, timeoutMode } = pickers
  return <>
    {dates.map(slot => createPortal(<SpringDateInput className="input" type={slot.type} label={tr(slot.label)}
      aria-label={tr(slot.label)} defaultValue={slot.value} step={slot.type === 'datetime-local' ? 1 : undefined}
      onValue={slot.change} />, slot.host, slot.label))}
    {createPortal(<SpringSelect className="input" defaultValue={timeoutMode.value}
      onChange={event => timeoutMode.change(event.target.value)}>
      <option value="inherit">{tr('继承全局默认')}</option>
      <option value="custom">{tr('自定义时限')}</option>
      <option value="unlimited">{tr('不限时')}</option>
    </SpringSelect>, timeoutMode.host)}
  </>
}
