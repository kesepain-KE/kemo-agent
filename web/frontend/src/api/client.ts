import type { UsageDimension, UsageFilters, UsagePeriod, UsageReport } from '../types/api'
import { nextLeaseSequence } from '../sessionClient'
import type { MemorySourcesResponse } from './contracts'
import type {
  AgentDeleteResponse,
  AgentsResponse,
  AuthStatusResponse,
  AvatarUploadResponse,
  CompletionSoundDeleteResponse,
  CompletionSoundFallbackResponse,
  CompletionSoundStatus,
  CompletionSoundUploadResponse,
  CronTaskDetailResponse,
  FailureSoundDeleteResponse,
  FailureSoundFallbackResponse,
  FailureSoundStatus,
  FailureSoundUploadResponse,
  ConfigFullResponse,
  ExpandsResponse,
  ExpandScope,
  FileDeleteResponse,
  FileMutationResponse,
  FileSortBy,
  FileSortOrder,
  HistoryResponse,
  ImportantMemoryResponse,
  KnowledgeDocumentResponse,
  KnowledgeResponse,
  KemoModelCapabilitiesResponse,
  KemoProviderModelsResponse,
  MemoryItemResponse,
  MemorySummaryResponse,
  MessageCheckResponse,
  MessageDeleteResponse,
  MessageStatusResponse,
  ModulePanelResponse,
  OverviewResponse,
  ActiveSessionResponse,
  PreferencesResponse,
  PromptDiagnosticsResponse,
  PlanMutationResponse,
  PlanRevisionResponse,
  PlanRevisionsResponse,
  PlanRollbackResponse,
  RuntimeStatusResponse,
  RuntimeLogCategory,
  RuntimeLogsResponse,
  SenseResponse,
  SessionDeleteAllResponse,
  SessionDeleteResponse,
  SessionCompressResponse,
  SessionCloseResponse,
  SessionReopenResponse,
  SessionMemoryExtractionResponse,
  SessionWithdrawIntegrationResponse,
  SessionRenameResponse,
  SessionSummary,
  SessionsResponse,
  SettingsResponse,
  SkillsResponse,
  SkillCategory,
  SkillDocumentResponse,
  SkillUploadResponse,
  SoulResponse,
  TasksResponse,
  TaskCleanupCategory,
  TaskCleanupPreview,
  TaskCleanupResult,
  TmpFilesResponse,
  TmpFilesDeleteResponse,
  UserFilesResponse,
  UsersResponse,
  VersionCheckResponse,
  VersionResponse,
} from '../types/api'

import { AVATAR_UPDATED_EVENT, apiBase, requestJson } from './transport'
export { ApiError, AUTH_REQUIRED_EVENT, AVATAR_UPDATED_EVENT } from './transport'
import {
  streamChat as streamChatImpl,
} from './streamClient'
import type { PersistedExecution } from './streamClient'
export { cancelRun, ChatRequestError, parseSseFrames, submitGuidance } from './streamClient'

export async function streamChat(...args: Parameters<typeof streamChatImpl>): ReturnType<typeof streamChatImpl> {
  // Public API contract: this facade delegates POST /api/chat (method: 'POST') SSE stream.
  return streamChatImpl(...args)
}

export async function getHealth(signal?: AbortSignal): Promise<{ status: string; service: string; version: number }> {
  return requestJson('/api/health', { signal })
}

export async function getUsers(signal?: AbortSignal): Promise<UsersResponse> {
  return requestJson('/api/users', { signal })
}

export async function getSessions(user: string,
  query = '',
  limit = 50,
  before = '',
  source = 'all',
  archiveDate = '',
  favoritesOnly = false, signal?: AbortSignal, tagId?: number,
  options: { recentFirst?: boolean; pinnedOnly?: boolean } = {}
): Promise<SessionsResponse> {
  const params = new URLSearchParams({ limit: String(limit), source })
  if (query.trim()) params.set('query', query.trim())
  if (before) params.set('before', before)
  if (archiveDate) params.set('date', archiveDate)
  if (favoritesOnly) params.set('favorites_only', 'true')
  if (options.recentFirst) params.set('recent_first', 'true')
  if (options.pinnedOnly) params.set('pinned_only', 'true')
  if (tagId !== undefined) params.set('tag_id', String(tagId))
  return requestJson(`/api/users/${encodeURIComponent(user)}/sessions?${params.toString()}`, { signal })
}

export async function patchSessionMarks(user: string, session: SessionSummary, changes: { pinned?: boolean; favorite?: boolean }): Promise<{ session: SessionSummary }> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(session.session_id)}/marks?source=${encodeURIComponent(session.source || 'web')}`, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(changes),
  })
}

export async function renameSession(user: string, sessionId: string, title: string): Promise<SessionRenameResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(sessionId)}`, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ title }),
  })
}

export async function restartSystem(port: number, force = false): Promise<{ ok: boolean; port: number; helper_pid?: number; already_requested?: boolean }> {
  return requestJson('/api/system/restart', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(force ? { port, force: true } : { port }),
  })
}

export async function getActiveSession(user: string, clientId = '', signal?: AbortSignal): Promise<ActiveSessionResponse> {
  const suffix = clientId ? `?client_id=${encodeURIComponent(clientId)}` : ''
  return requestJson(`/api/users/${encodeURIComponent(user)}/sessions/active${suffix}`, { signal })
}

export async function createSession(user: string, clientId = ''): Promise<ActiveSessionResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/sessions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ client_id: clientId }),
  })
}

export async function closeSession(
  user: string,
  sessionId: string,
  clientId = '',
): Promise<SessionCloseResponse> {
  const suffix = clientId ? `?client_id=${encodeURIComponent(clientId)}` : ''
  return requestJson(
    `/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(sessionId)}/close${suffix}`,
    { method: 'POST' },
  )
}

export async function retrySessionSummary(
  user: string,
  sessionId: string,
): Promise<{ queued: boolean; session: SessionSummary }> {
  return requestJson(
    `/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(sessionId)}/summary/retry`,
    { method: 'POST' },
  )
}

export async function touchSessionLease(
  user: string, sessionId: string, clientId: string, keepalive = false, signal?: AbortSignal,
): Promise<boolean> {
  const response = await requestJson<{ leased: boolean }>(
    `/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(sessionId)}/lease`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_id: clientId, lease_sequence: nextLeaseSequence(clientId) }),
      keepalive,
      signal,
    },
  )
  return response.leased === true
}

export async function releaseSessionLease(
  user: string,
  sessionId: string,
  clientId: string,
  keepalive = false,
): Promise<void> {
  await requestJson(
    `/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(sessionId)}/lease/release`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_id: clientId, lease_sequence: nextLeaseSequence(clientId) }),
      keepalive,
    },
  )
}

export async function getHistory(user: string,
  sessionId: string,
  options: { limit?: number; before?: number; source?: string; view?: 'turns' | 'process' | 'tool' | 'recovery'
    integrationId?: string; after?: number; toolSeq?: number } = {}, signal?: AbortSignal
): Promise<HistoryResponse> {
  const query = new URLSearchParams()
  if (options.source) query.set('source', options.source)
  if (options.limit !== undefined) query.set('limit', String(options.limit))
  if (options.before !== undefined) query.set('before', String(options.before))
  if (options.view) query.set('view', options.view)
  if (options.integrationId) query.set('integration_id', options.integrationId)
  if (options.after !== undefined) query.set('after', String(options.after))
  if (options.toolSeq !== undefined) query.set('tool_seq', String(options.toolSeq))
  const suffix = query.size ? `?${query.toString()}` : ''
  return requestJson(`/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(sessionId)}/history${suffix}`, { signal }
  )
}

export async function deleteSession(
  user: string,
  sessionId: string,
  clientId = '',
): Promise<SessionDeleteResponse> {
  const suffix = clientId ? `?client_id=${encodeURIComponent(clientId)}` : ''
  return requestJson(
    `/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(sessionId)}${suffix}`,
    { method: 'DELETE' },
  )
}

export async function compressSession(
  user: string,
  sessionId: string,
): Promise<SessionCompressResponse> {
  return requestJson(
    `/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(sessionId)}/compress`,
    { method: 'POST' },
  )
}

export async function withdrawIntegration(
  user: string,
  sessionId: string,
  expectedIntegrationId: string,
  expectedIntegrationCount: number,
  prompt: string,
  uploadedFiles: string[] = [],
  uploadChecksums?: Record<string, string>,
): Promise<SessionWithdrawIntegrationResponse> {
  return requestJson(
    `/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(sessionId)}/withdraw-integration`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        expected_integration_id: expectedIntegrationId, expected_integration_count: expectedIntegrationCount, prompt,
        ...(uploadedFiles.length ? { uploaded_files: uploadedFiles, upload_checksums: uploadChecksums } : {}),
      }),
    },
  )
}

export async function deleteAllSessions(user: string, clientId = ''): Promise<SessionDeleteAllResponse> {
  const params = new URLSearchParams({ source: 'all' })
  if (clientId) params.set('client_id', clientId)
  return requestJson(
    `/api/users/${encodeURIComponent(user)}/sessions?${params.toString()}`,
    { method: 'DELETE' },
  )
}

export interface SessionExecutionStopJob {
  job_id: string
  status: string
  stoppable: boolean
  requested: boolean
  confirmed: boolean
  reason: string
}
export interface SessionExecutionStopResponse {
  user: string
  source: 'web'
  session_id: string
  status: 'stopped' | 'stopping' | 'unknown'
  requested: boolean
  confirmed: boolean
  jobs: SessionExecutionStopJob[]
  execution?: PersistedExecution | null
}

export async function stopSessionExecution(
  user: string,
  sessionId: string,
  source = 'web',
): Promise<SessionExecutionStopResponse> {
  const query = new URLSearchParams({ source })
  return requestJson(
    `/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(sessionId)}/execution/stop?${query.toString()}`,
    { method: 'POST' },
  )
}

export async function getAuthStatus(signal?: AbortSignal): Promise<AuthStatusResponse> {
  return requestJson('/api/auth/status', { signal })
}

export async function loginWithToken(token: string): Promise<AuthStatusResponse> {
  return requestJson('/api/auth/token', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token }),
  })
}

export async function loginAuth(
  username: string,
  password: string,
): Promise<AuthStatusResponse> {
  return requestJson('/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  })
}

export async function logoutAuth(): Promise<{ authenticated: boolean }> {
  return requestJson('/api/auth/logout', { method: 'POST' })
}

export async function getOverview(user: string, sessionId = '', signal?: AbortSignal): Promise<OverviewResponse> {
  const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''
  return requestJson(`/api/users/${encodeURIComponent(user)}/overview${query}`, { signal })
}

export async function getRuntimeStatus(user: string,
  sessionId = '',
  sections: string[] = [], signal?: AbortSignal
): Promise<RuntimeStatusResponse> {
  const query = new URLSearchParams()
  if (sessionId) query.set('session_id', sessionId)
  if (sections.length) query.set('sections', sections.join(','))
  const suffix = query.size ? `?${query.toString()}` : ''
  return requestJson(`/api/users/${encodeURIComponent(user)}/runtime/status${suffix}`, { signal })
}

export function getTokenReport(user: string, period: UsagePeriod, dimension: UsageDimension,
  filters: UsageFilters, page: number, signal?: AbortSignal): Promise<UsageReport> {
  const query = new URLSearchParams({ period, dimension, page: String(page), ...filters })
  return requestJson(`/api/users/${encodeURIComponent(user)}/runtime/tokens?${query}`, { signal })
}

export async function getRuntimeLogs(user: string, category: RuntimeLogCategory = 'all', page = 1, refresh = false, signal?: AbortSignal
): Promise<RuntimeLogsResponse> {
  const query = new URLSearchParams({ category, page: String(page), page_size: '25', refresh: String(refresh) })
  return requestJson(`/api/users/${encodeURIComponent(user)}/runtime/logs?${query}`, { signal })
}

export async function getTasks(user: string, sessionId = '', signal?: AbortSignal): Promise<TasksResponse> {
  const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks${query}`, { signal })
}

export async function previewTaskCleanup(user: string, category: TaskCleanupCategory, sessionId = ''): Promise<TaskCleanupPreview> {
  const query = new URLSearchParams({ category, source: 'web', session_id: sessionId })
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks/cleanup?${query}`)
}

export async function cleanupCompletedTasks(user: string, category: TaskCleanupCategory,
  items: Array<{ id: string; version: string }>, sessionId = ''): Promise<TaskCleanupResult> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks/cleanup`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ category, source: 'web', session_id: sessionId, items }),
  })
}

export async function reopenSession(
  user: string,
  sessionId: string,
  clientId = '',
): Promise<SessionReopenResponse> {
  return requestJson(
    `/api/users/${encodeURIComponent(user)}/sessions/${encodeURIComponent(sessionId)}/reopen`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_id: clientId }),
    },
  )
}

export async function getCron(user: string, taskId: string, signal?: AbortSignal): Promise<CronTaskDetailResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks/crons/${encodeURIComponent(taskId)}`, { signal })
}

export async function editPlan(
  user: string,
  planId: string,
  changes: Record<string, unknown>,
  sessionId: string,
  source = "web",
): Promise<PlanMutationResponse> {
  const query = new URLSearchParams({ session_id: sessionId, source })
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks/plans/${encodeURIComponent(planId)}/edit?${query.toString()}`, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(changes),
  })
}

export async function retryPlanStep(
  user: string,
  planId: string,
  stepId: string,
  revision: number,
  sessionId: string,
  source = "web",
): Promise<PlanMutationResponse> {
  const query = new URLSearchParams({ session_id: sessionId, source })
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks/plans/${encodeURIComponent(planId)}/steps/${encodeURIComponent(stepId)}/retry?${query.toString()}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ revision }),
  })
}

export async function getPlanRevisions(user: string,
  planId: string,
  sessionId: string,
  source = "web", signal?: AbortSignal
): Promise<PlanRevisionsResponse> {
  const query = new URLSearchParams({ session_id: sessionId, source })
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks/plans/${encodeURIComponent(planId)}/revisions?${query.toString()}`, { signal })
}

export async function getPlanRevision(user: string,
  planId: string,
  revision: number,
  sessionId: string,
  source = "web", signal?: AbortSignal
): Promise<PlanRevisionResponse> {
  const query = new URLSearchParams({ session_id: sessionId, source })
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks/plans/${encodeURIComponent(planId)}/revisions/${revision}?${query.toString()}`, { signal })
}

export async function rollbackPlan(
  user: string,
  planId: string,
  revision: number,
  currentRevision: number,
  sessionId: string,
  source = "web",
): Promise<PlanRollbackResponse> {
  const query = new URLSearchParams({ session_id: sessionId, source })
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks/plans/${encodeURIComponent(planId)}/rollback?${query.toString()}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ revision, current_revision: currentRevision }),
  })
}

export async function commandPlan(
  user: string,
  planId: string,
  action: 'pause' | 'cancel',
  sessionId = "",
  source = "web",
): Promise<Record<string, unknown>> {
  const query = new URLSearchParams({ session_id: sessionId, source })
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks/plans/${encodeURIComponent(planId)}/actions/${action}?${query.toString()}`, {
    method: 'POST',
  })
}

export async function deletePlan(
  user: string,
  planId: string,
  sessionId = "",
  source = "web",
): Promise<Record<string, unknown>> {
  const query = new URLSearchParams({ session_id: sessionId, source })
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks/plans/${encodeURIComponent(planId)}?${query.toString()}`, { method: 'DELETE' })
}

export async function updateCron(user: string, taskId: string, task: Record<string, unknown>): Promise<Record<string, unknown>> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks/crons/${encodeURIComponent(taskId)}`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(task),
  })
}

export async function createCron(user: string, task: Record<string, unknown>): Promise<Record<string, unknown>> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks/crons`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(task),
  })
}

export async function deleteCron(user: string, taskId: string): Promise<Record<string, unknown>> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/tasks/crons/${encodeURIComponent(taskId)}`, { method: 'DELETE' })
}

export async function getKnowledge(user: string, signal?: AbortSignal): Promise<KnowledgeResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/knowledge`, { signal })
}

export async function getKnowledgeDocument(user: string, scope: string, path: string, signal?: AbortSignal): Promise<KnowledgeDocumentResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/knowledge/${encodeURIComponent(scope)}/document?path=${encodeURIComponent(path)}`, { signal })
}

export async function putKnowledgeDocument(user: string, scope: string, path: string, content: string): Promise<Record<string, unknown>> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/knowledge/${encodeURIComponent(scope)}/document?path=${encodeURIComponent(path)}`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content }),
  })
}

export function getKnowledgeFilePreviewUrl(user: string, scope: string, path: string): string {
  return `${apiBase}/api/users/${encodeURIComponent(user)}/knowledge/${encodeURIComponent(scope)}/preview?path=${encodeURIComponent(path)}`
}

export function getKnowledgeFileDownloadUrl(user: string, scope: string, path: string): string {
  return `${apiBase}/api/users/${encodeURIComponent(user)}/knowledge/${encodeURIComponent(scope)}/download?path=${encodeURIComponent(path)}`
}

export async function uploadKnowledgeFile(user: string, scope: string, path: string, file: File): Promise<Record<string, unknown>> {
  const body = new FormData()
  body.append('file', file)
  return requestJson(`/api/users/${encodeURIComponent(user)}/knowledge/${encodeURIComponent(scope)}/upload?path=${encodeURIComponent(path)}`, {
    method: 'POST', body,
  })
}

export async function createKnowledgeEntry(user: string, scope: string, path: string, kind: 'file' | 'directory'): Promise<Record<string, unknown>> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/knowledge/${encodeURIComponent(scope)}/entry?path=${encodeURIComponent(path)}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kind }),
  })
}

export async function transferKnowledgeEntry(user: string, scope: string, path: string, action: 'copy' | 'move', targetScope: string, targetPath: string, autoRename = false): Promise<{ target_scope: string; new_relative_path: string }> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/knowledge/${encodeURIComponent(scope)}/entry?path=${encodeURIComponent(path)}`, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action, target_scope: targetScope, target_path: targetPath, ...(autoRename ? { auto_rename: true } : {}) }),
  })
}

export async function deleteKnowledgeEntry(user: string, scope: string, path: string): Promise<Record<string, unknown>> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/knowledge/${encodeURIComponent(scope)}/entry?path=${encodeURIComponent(path)}`, { method: 'DELETE' })
}

export async function deleteKnowledgeDocument(user: string, scope: string, path: string): Promise<Record<string, unknown>> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/knowledge/${encodeURIComponent(scope)}/document?path=${encodeURIComponent(path)}`, { method: 'DELETE' })
}

export async function getSkills(user: string, signal?: AbortSignal): Promise<SkillsResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/skills`, { signal })
}

export async function getSkillDocument(user: string, category: SkillCategory, name: string, signal?: AbortSignal): Promise<SkillDocumentResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/skills/${category}/document?name=${encodeURIComponent(name)}`, { signal })
}

export async function putSkillDocument(user: string, category: SkillCategory, name: string, content: string): Promise<SkillDocumentResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/skills/${category}/document?name=${encodeURIComponent(name)}`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content }),
  })
}

export async function uploadUserSkills(user: string, file: File): Promise<SkillUploadResponse> {
  const formData = new FormData()
  formData.append('file', file)
  return requestJson(`/api/users/${encodeURIComponent(user)}/skills/user-created/upload`, {
    method: 'POST',
    body: formData,
  })
}

export async function deleteSkill(user: string, category: SkillCategory, name: string): Promise<{ user: string; category: SkillCategory; name: string; path: string; deleted: boolean }> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/skills/${category}?name=${encodeURIComponent(name)}`, { method: 'DELETE' })
}

export async function setSkillEnabled(user: string, category: SkillCategory, name: string, enabled: boolean): Promise<{ enabled: boolean }> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/skills/${category}/enabled?name=${encodeURIComponent(name)}`, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled }),
  })
}

export function getSkillDownloadUrl(user: string, category: SkillCategory, name: string): string {
  return `${apiBase}/api/users/${encodeURIComponent(user)}/skills/${category}/download?name=${encodeURIComponent(name)}`
}

export async function getSense(user: string, signal?: AbortSignal): Promise<SenseResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/sense`, { signal })
}

export async function refreshSenseModule(user: string, moduleName: string): Promise<void> {
  await requestJson(
    `/api/users/${encodeURIComponent(user)}/sense/${encodeURIComponent(moduleName)}/refresh`,
    { method: 'POST' },
  )
}

export async function getSenseModulePanel(user: string, moduleName: string, signal?: AbortSignal): Promise<ModulePanelResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/sense/${encodeURIComponent(moduleName)}/panel`, { signal })
}

export async function putSenseModulePanel(
  user: string,
  moduleName: string,
  values: Record<string, string | number | boolean>,
  clearSecrets: string[] = [],
): Promise<ModulePanelResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/sense/${encodeURIComponent(moduleName)}/panel`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ values, clear_secrets: clearSecrets }),
  })
}

export async function setSenseModuleEnabled(
  user: string,
  moduleName: string,
  enabled: boolean,
): Promise<void> {
  await requestJson(
    `/api/users/${encodeURIComponent(user)}/sense/${encodeURIComponent(moduleName)}/enabled`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    },
  )
}

export async function deleteSenseModule(user: string, moduleName: string): Promise<void> {
  await requestJson(
    `/api/users/${encodeURIComponent(user)}/sense/${encodeURIComponent(moduleName)}`,
    { method: 'DELETE' },
  )
}

export async function getSettings(user: string, signal?: AbortSignal, includeStorageStatus = false): Promise<SettingsResponse> {
  const query = includeStorageStatus ? '?include_storage_status=true' : ''
  return requestJson(`/api/users/${encodeURIComponent(user)}/settings${query}`, { signal })
}

export async function getVersion(signal?: AbortSignal): Promise<VersionResponse> {
  return requestJson('/api/version', { signal })
}

export async function getVersionCheck(refresh = false, signal?: AbortSignal): Promise<VersionCheckResponse> {
  const query = refresh ? '?refresh=true' : ''
  return requestJson(`/api/version/check${query}`, { signal })
}

export async function getUserConfig(user: string, signal?: AbortSignal): Promise<ConfigFullResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/config/full`, { signal })
}

export async function patchUserConfig(user: string, changes: Record<string, unknown>): Promise<ConfigFullResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/config`, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ changes }),
  })
}

export async function getKemoProviderModels(user: string, refresh = false, signal?: AbortSignal): Promise<KemoProviderModelsResponse> {
  const query = refresh ? '?refresh=true' : ''
  return requestJson(`/api/users/${encodeURIComponent(user)}/provider/models${query}`, { signal })
}

export async function getKemoModelCapabilities(user: string,
  model: string,
  refresh = false, signal?: AbortSignal
): Promise<KemoModelCapabilitiesResponse> {
  const query = new URLSearchParams({ model })
  if (refresh) query.set('refresh', 'true')
  return requestJson(`/api/users/${encodeURIComponent(user)}/provider/model-capabilities?${query.toString()}`, { signal }
  )
}

export async function getGlobalConfig(signal?: AbortSignal): Promise<{ scope: string; config: Record<string, unknown>; redacted_paths: string[] }> {
  return requestJson('/api/global-config', { signal })
}

export async function patchGlobalConfig(changes: Record<string, unknown>): Promise<Record<string, unknown>> {
  return requestJson('/api/global-config', {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ changes }),
  })
}

export async function getPreferences(user: string, signal?: AbortSignal): Promise<PreferencesResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/preferences`, { signal })
}

export async function patchPreferences(user: string, changes: Partial<Omit<PreferencesResponse['appearance'], 'language' | 'background'>>): Promise<PreferencesResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/preferences`, {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(changes),
  })
}

export function getMemoryNeighbors(user: string, id: string, signal?: AbortSignal) {
  return requestJson<{ matches: Array<{ id: string; revision: number; memory_ref: string; kind: string; from: string; to: string }> }>(
    `/api/users/${encodeURIComponent(user)}/memory/query`, {
      method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'neighbors', id, validity: ['active', 'historical', 'needs_review'] }),
    })
}

export function setMemoryCatalog(user: string, change: Record<string, unknown>) {
  return requestJson<{ status: string; revision: number }>(`/api/users/${encodeURIComponent(user)}/memory/catalog`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(change),
  })
}

export async function getMemorySummary(user: string, signal?: AbortSignal, query = ''): Promise<MemorySummaryResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/memory/summary`, query ? {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ query }), signal,
  } : { signal })
}

export async function getMemoryItem(user: string, tier: string, filename: string, signal?: AbortSignal): Promise<MemoryItemResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/memory/item?tier=${encodeURIComponent(tier)}&filename=${encodeURIComponent(filename)}`, { signal })
}

export function getMemorySources(user: string, memoryRef: string, { archiveId = '', offset = 0 } = {}, signal?: AbortSignal): Promise<MemorySourcesResponse> {
  const query = new URLSearchParams({ memory_ref: memoryRef, offset: String(offset) })
  if (archiveId) query.set('archive_id', archiveId)
  return requestJson(`/api/users/${encodeURIComponent(user)}/memory/sources?${query}`, { signal, cache: 'no-store' })
}

export async function putMemory(user: string, filename: string, content: string, tier?: string): Promise<MemoryItemResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/memory/item?filename=${encodeURIComponent(filename)}`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content, tier }),
  })
}

export async function deleteMemory(user: string, tier: string, filename: string): Promise<Record<string, unknown>> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/memory/item?tier=${encodeURIComponent(tier)}&filename=${encodeURIComponent(filename)}`, { method: 'DELETE' })
}

export async function getImportantMemory(user: string, signal?: AbortSignal): Promise<ImportantMemoryResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/memory/important`, { signal, cache: 'no-store' })
}

export async function refreshImportantMemory(user: string): Promise<{ status: 'running'; started: boolean }> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/memory/important/refresh`, { method: 'POST' })
}

export async function updateImportantMemory(user: string, content: string): Promise<ImportantMemoryResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/memory/important`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content }),
  })
}

export async function getUserFiles(user: string,
  scope: 'file_upload' | 'download',
  path = '',
  search = '',
  page = 1,
  pageSize = 6,
  sortBy: FileSortBy = 'name',
  sortOrder: FileSortOrder = 'asc', signal?: AbortSignal
): Promise<UserFilesResponse> {
  const query = new URLSearchParams({ path, search, page: String(page), page_size: String(pageSize), sort_by: sortBy, sort_order: sortOrder })
  return requestJson(`/api/users/${encodeURIComponent(user)}/files/${scope}?${query.toString()}`, { signal })
}

export function getUserFileDownloadUrl(
  user: string,
  scope: 'file_upload' | 'download',
  path: string,
): string {
  return `${apiBase}/api/users/${encodeURIComponent(user)}/files/${scope}/download?path=${encodeURIComponent(path)}`
}

export function getUserArtifactUrl(
  user: string,
  checksum: string,
  path: string,
  size: number,
): string {
  const query = new URLSearchParams({ path, size: String(size) })
  return `${apiBase}/api/users/${encodeURIComponent(user)}/artifacts/${encodeURIComponent(checksum)}?${query.toString()}`
}

export function getUserFilePreviewUrl(
  user: string,
  scope: 'file_upload' | 'download',
  path: string,
): string {
  return `${apiBase}/api/users/${encodeURIComponent(user)}/files/${scope}/preview?path=${encodeURIComponent(path)}`
}

export function getUserAttachmentThumbnailUrl(
  user: string,
  checksum: string,
  path = '',
  area: 'file_upload' | 'download' = 'file_upload',
): string {
  const query = path ? `?path=${encodeURIComponent(path)}${area === 'download' ? '&area=download' : ''}` : ''
  return `${apiBase}/api/users/${encodeURIComponent(user)}/attachment-thumbnails/${encodeURIComponent(checksum)}${query}`
}

export function getNativeMediaPreviewUrl(user: string, sessionId: string, callId: string, assetId: string) {
  const query = new URLSearchParams({ session_id: sessionId, call_id: callId })
  return `${apiBase}/api/users/${encodeURIComponent(user)}/native-media/${encodeURIComponent(assetId)}/preview?${query}`
}

export function getTmpFilePreviewUrl(path: string): string {
  return `${apiBase}/api/tmp/preview?path=${encodeURIComponent(path)}`
}

export function getTmpFileDownloadUrl(path: string): string {
  return `${apiBase}/api/tmp/download?path=${encodeURIComponent(path)}`
}

export async function deleteUserFiles(
  user: string,
  scope: 'file_upload' | 'download',
  paths: string[],
): Promise<TmpFilesDeleteResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/files/${scope}/delete-many`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ paths }),
  })
}

export async function deleteAllUserFiles(
  user: string,
  scope: 'file_upload' | 'download',
): Promise<TmpFilesDeleteResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/files/${scope}/all`, { method: 'DELETE' })
}

export async function uploadUserFile(user: string, scope: 'file_upload' | 'download', path: string, file: File): Promise<FileMutationResponse> {
  const body = new FormData()
  body.append('file', file)
  return requestJson(`/api/users/${encodeURIComponent(user)}/files/${scope}/upload?path=${encodeURIComponent(path)}`, { method: 'POST', body })
}

export async function moveUserFile(user: string, scope: 'file_upload' | 'download', path: string, newPath: string): Promise<FileMutationResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/files/${scope}/move?path=${encodeURIComponent(path)}&new_path=${encodeURIComponent(newPath)}`, { method: 'PATCH' })
}

export async function getTmpFiles(path = '', search = '', page = 1, pageSize = 6, sortBy: FileSortBy = 'name', sortOrder: FileSortOrder = 'asc', signal?: AbortSignal): Promise<TmpFilesResponse> {
  const query = new URLSearchParams({ path, search, page: String(page), page_size: String(pageSize), sort_by: sortBy, sort_order: sortOrder })
  return requestJson(`/api/tmp?${query.toString()}`, { signal })
}

export async function deleteTmpFiles(paths: string[]): Promise<TmpFilesDeleteResponse> {
  return requestJson('/api/tmp/delete-many', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ paths }),
  })
}

export async function deleteAllTmpFiles(): Promise<TmpFilesDeleteResponse> {
  return requestJson('/api/tmp/all', { method: 'DELETE' })
}

export function getUserAvatarUrl(user: string, revision?: string | number): string {
  const suffix = revision === undefined ? '' : `?v=${encodeURIComponent(String(revision))}`
  return `${apiBase}/api/users/${encodeURIComponent(user)}/avatar${suffix}`
}

export async function uploadUserAvatar(user: string, file: File): Promise<AvatarUploadResponse> {
  const body = new FormData()
  body.append('file', file)
  const result = await requestJson<AvatarUploadResponse>(
    `/api/users/${encodeURIComponent(user)}/avatar`,
    { method: 'POST', body },
  )
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(AVATAR_UPDATED_EVENT, { detail: { user } }))
  }
  return result
}

export function getCompletionSoundUrl(user: string, revision?: string | number): string {
  const suffix = revision === undefined ? '' : `?v=${encodeURIComponent(String(revision))}`
  return `${apiBase}/api/users/${encodeURIComponent(user)}/completion-sound${suffix}`
}

export async function getCompletionSoundStatus(user: string, signal?: AbortSignal): Promise<CompletionSoundStatus> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/completion-sound/status`, { signal })
}

export async function uploadCompletionSound(user: string, file: File): Promise<CompletionSoundUploadResponse> {
  const body = new FormData()
  body.append('file', file)
  return requestJson(`/api/users/${encodeURIComponent(user)}/completion-sound`, {
    method: 'POST',
    body,
  })
}

export async function deleteCompletionSound(user: string): Promise<CompletionSoundDeleteResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/completion-sound`, {
    method: 'DELETE',
  })
}

export async function playCompletionSoundFallback(user: string): Promise<CompletionSoundFallbackResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/completion-sound/fallback`, {
    method: 'POST',
  })
}

export function getFailureSoundUrl(user: string, revision?: string | number): string {
  const suffix = revision === undefined ? '' : `?v=${encodeURIComponent(String(revision))}`
  return `${apiBase}/api/users/${encodeURIComponent(user)}/failure-sound${suffix}`
}

export async function getFailureSoundStatus(user: string, signal?: AbortSignal): Promise<FailureSoundStatus> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/failure-sound/status`, { signal })
}

export async function uploadFailureSound(user: string, file: File): Promise<FailureSoundUploadResponse> {
  const body = new FormData()
  body.append('file', file)
  return requestJson(`/api/users/${encodeURIComponent(user)}/failure-sound`, {
    method: 'POST',
    body,
  })
}

export async function deleteFailureSound(user: string): Promise<FailureSoundDeleteResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/failure-sound`, {
    method: 'DELETE',
  })
}

export async function playFailureSoundFallback(user: string): Promise<FailureSoundFallbackResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/failure-sound/fallback`, {
    method: 'POST',
  })
}

export async function getAgents(user: string, signal?: AbortSignal): Promise<AgentsResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/agents`, { signal })
}

export async function deleteUserAgent(user: string, agent: string): Promise<AgentDeleteResponse> {
  return requestJson(
    `/api/users/${encodeURIComponent(user)}/agents/${encodeURIComponent(agent)}`,
    { method: 'DELETE' },
  )
}

export async function getMessageStatus(user: string, signal?: AbortSignal): Promise<MessageStatusResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/message/status`, { signal })
}

export async function checkMessageModule(user: string, moduleName: string): Promise<MessageCheckResponse> {
  return requestJson(
    `/api/users/${encodeURIComponent(user)}/message/modules/${encodeURIComponent(moduleName)}/check`,
    { method: 'POST' },
  )
}

export async function deleteMessageModule(user: string, moduleName: string): Promise<MessageDeleteResponse> {
  return requestJson(
    `/api/users/${encodeURIComponent(user)}/message/modules/${encodeURIComponent(moduleName)}`,
    { method: 'DELETE' },
  )
}

export function messageFileDownloadUrl(user: string, moduleName: string, path: string): string {
  return messageFileUrl(user, moduleName, path, 'download')
}

export function messageFilePreviewUrl(user: string, moduleName: string, path: string): string {
  return messageFileUrl(user, moduleName, path, 'preview')
}

function messageFileUrl(user: string, moduleName: string, path: string, action: 'download' | 'preview'): string {
  return `${apiBase}/api/users/${encodeURIComponent(user)}/message/modules/${encodeURIComponent(moduleName)}/files/${action}?path=${encodeURIComponent(path)}`
}

export async function getUserSoul(user: string, signal?: AbortSignal): Promise<SoulResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/soul`, { signal })
}

export async function updateUserSoul(user: string, content: string): Promise<SoulResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/soul`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ content }),
  })
}

export async function getGlobalSoul(signal?: AbortSignal): Promise<SoulResponse> {
  return requestJson('/api/global-soul', { signal })
}

export function getLogoUrl(): string {
  return `${apiBase}/api/logo`
}

export async function getExpands(user: string, signal?: AbortSignal, includeFiles = true): Promise<ExpandsResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/expand${includeFiles ? '' : '?include_files=false'}`, { signal })
}

export async function refreshExpandModule(user: string, scope: ExpandScope, moduleName: string): Promise<void> {
  await requestJson(
    `/api/users/${encodeURIComponent(user)}/expand/${scope}/${encodeURIComponent(moduleName)}/refresh`,
    { method: 'POST' },
  )
}

export async function getChatProviderModels(user: string, signal?: AbortSignal): Promise<import('../types/api').ChatProviderModelsResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/provider/chat-models`, { signal })
}

export async function getExpandModulePanel(user: string, scope: ExpandScope, moduleName: string, signal?: AbortSignal): Promise<ModulePanelResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/expand/${scope}/${encodeURIComponent(moduleName)}/panel`, { signal })
}

export async function putExpandModulePanel(
  user: string,
  scope: ExpandScope,
  moduleName: string,
  values: Record<string, string | number | boolean>,
  clearSecrets: string[] = [],
): Promise<ModulePanelResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/expand/${scope}/${encodeURIComponent(moduleName)}/panel`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ values, clear_secrets: clearSecrets }),
  })
}

export async function invokeExpandModulePanelAction(
  user: string,
  scope: ExpandScope,
  moduleName: string,
  command: string,
  params: Record<string, string | number | boolean>,
): Promise<ModulePanelResponse> {
  return requestJson(`/api/users/${encodeURIComponent(user)}/expand/${scope}/${encodeURIComponent(moduleName)}/panel/action`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ command, params }),
  })
}

export async function setExpandModuleEnabled(
  user: string,
  scope: ExpandScope,
  moduleName: string,
  enabled: boolean,
): Promise<void> {
  await requestJson(
    `/api/users/${encodeURIComponent(user)}/expand/${scope}/${encodeURIComponent(moduleName)}/enabled`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    },
  )
}

export async function deleteExpandModule(user: string, moduleName: string): Promise<void> {
  await requestJson(
    `/api/users/${encodeURIComponent(user)}/expand/user/${encodeURIComponent(moduleName)}`,
    { method: 'DELETE' },
  )
}
