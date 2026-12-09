import type { z } from 'zod'
import type { todoBoardSchema, todoResponseSchema } from './contracts'
import { requestJson } from './transport'

export type TodoBoard = z.infer<typeof todoBoardSchema>

export function getRunTodo(user: string, sessionId: string, signal?: AbortSignal, integrationId?: string) {
  const params = new URLSearchParams({ source: 'web' })
  if (integrationId) params.set('integration_id', integrationId)
  const path = `/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(sessionId)}/todo?${params}`
  return requestJson<z.infer<typeof todoResponseSchema>>(path, { signal })
}
