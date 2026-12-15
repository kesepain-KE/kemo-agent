import { useEffect } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { createCron, getCron, updateCron } from '../api/client'
import { t as tr } from '../i18n'
import { openCronDialog } from '../reference/cronEditor.js'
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
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    let dialog: ReturnType<typeof openCronDialog> | undefined

    const open = (task: CronTaskSummary | null) => {
      if (signal.aborted) return
      dialog = openCronDialog(task, {
        reenable,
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
  return null
}
