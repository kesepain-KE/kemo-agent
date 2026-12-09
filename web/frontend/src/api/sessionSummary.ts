import type { QueryClient } from '@tanstack/react-query'
import type { z } from 'zod'
import type { sessionSummarySchema } from './contracts'
import { requestJson } from './transport'

export const sessionSummaryKey = (user: string, sessionId: string) => ['session-summary-card', user, sessionId] as const

export function getSessionSummary(user: string, sessionId: string, signal: AbortSignal) {
  const path = `/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(sessionId)}/summary-card?source=web`
  return requestJson<z.infer<typeof sessionSummarySchema>>(path, { signal })
}

export function refreshSessionSummary(client: QueryClient, user: string, sessionId: string) {
  const filters = { queryKey: sessionSummaryKey(user, sessionId), exact: true }
  void client.cancelQueries(filters).then(() => client.invalidateQueries(filters))
}
