import { z } from 'zod'
import { ApiError, requestJson } from '../api/transport'
import { t } from '../i18n'

export const kinds = ['knowledge', 'agent', 'tool', 'skill', 'sense', 'expand', 'message_route', 'super_workflow'] as const
export const otherTag = '其他'
const kind = z.enum(kinds)
const scope = z.enum(['user', 'shared', 'global'])
const strings = z.array(z.string())
const optString = z.string().optional()
const count = z.number().nonnegative().int()
const sourceTrust = z.enum(['official', 'third_party', 'local'])
const key = z.object({ source_id: z.string(), package_id: z.string() })
const catalogEntry = z.object({
  source_id: z.string(),
  source_name: optString,
  source_trust: sourceTrust.optional(),
  id: z.string(),
  name: z.string(),
  summary: z.string(),
  primary_kind: kind,
  kinds: z.array(kind).default([]),
  version: z.string(),
  developer: z.object({ name: z.string(), avatar_url: optString }).optional(),
  images: strings.default([]),
  downloads: count.optional(),
  published_at: optString,
  license: optString,
  compatibility: z.string(),
  compatible: z.boolean().optional(),
  supported_scopes: z.array(scope),
  tags: strings.default([]),
  method: z.object({ document: z.string() }).optional(),
  permissions: strings.default([]),
  source_url: optString,
  readme_url: optString,
  issues_url: optString,
  privacy_url: optString,
  status: z.enum(['installed', 'update_available', 'unavailable']).optional(),
})
const detailSchema = z.object({
  package: catalogEntry,
  bound_scopes: z.array(scope).optional(),
  description: optString,
  versions: z.array(catalogEntry),
  network_domains: strings.default([]),
  configuration: strings.default([]),
  data_policy: optString,
})
const question = z.object({
  'x-ui': z.enum(['select', 'multiselect', 'text', 'textarea', 'number', 'boolean', 'secret']),
  title: optString,
  description: optString,
  enum: strings.optional(),
  items: z.object({ enum: strings.optional() }).optional(),
  allow_custom: z.boolean().optional(),
  default: z.union([z.string(), z.number(), z.boolean(), strings]).optional(),
  minimum: z.number().optional(),
  maximum: z.number().optional(),
  minLength: count.optional(),
  maxLength: count.optional(),
  minItems: count.optional(),
  maxItems: count.optional(),
})
const questions = z.object({
  type: z.literal('object'),
  required: strings.default([]),
  properties: z.record(z.string(), question),
})
const taskActionType = z.enum(['install', 'update', 'uninstall', 'repair', 'materialize'])
const setupSchema = z.object({
  summary: z.string(), component: z.string(), guide: z.string(), guide_sha256: z.string(),
  external_network: z.boolean(), executes_build: z.boolean(), starts_service: z.boolean(),
})
const deployment = {
  setup_status: optString, setup_stage: optString, runtime_status: optString, setup_attempt: count.optional(),
}
const previewSchema = z.object({
  setup: setupSchema.optional(),
  preview_id: z.string(),
  action: taskActionType,
  name: z.string(),
  version: optString,
  package_sha256: optString,
  expires_at: optString,
  install_scope: scope,
  binding_scope: scope.optional(),
  permissions: strings.default([]),
  network_domains: strings.default([]),
  targets: strings.default([]),
  changes: strings.default([]),
  dependencies: strings.default([]),
  restart_required: z.boolean().optional(),
  can_remove_data: z.boolean().optional(),
  questions_schema: questions.optional(),
  secret_questions_schema: questions.optional(),
}).refine(preview => Object.values(preview.questions_schema?.properties || {}).every(field => field['x-ui'] !== 'secret')
  && Object.values(preview.secret_questions_schema?.properties || {}).every(field => field['x-ui'] === 'secret'))
const taskSchema = z.object({
  ...deployment, install_status: optString,
  setup_evidence: z.object({ exit_code: z.number(), checked_at: z.string(), version: z.string() }).optional(),
  store_task_id: z.string(), package_id: z.string(), name: optString, action: taskActionType,
  status: z.string(), source: optString, session_id: optString, agent_task_id: optString,
  agent_name: optString, created_at: z.string(), from_version: optString, to_version: optString,
  restart_required: z.boolean().optional(), error_code: optString, queue_position: count.optional(),
  execution_status: optString, active_tool: optString, execution_live: z.boolean().optional(),
  can_cancel: z.boolean().optional(), can_retry: z.boolean().optional(), retry_requires_confirmation: z.boolean().optional(),
  can_clear: z.boolean().optional(),
})
const sourceState = z.enum(['listed', 'unlisted', 'unavailable'])
const binding = key.extend({
  ...deployment, setup: setupSchema.optional(), can_setup: z.boolean().optional(),
  id: z.string(), name: optString, source_name: optString, version: z.string(), install_scope: scope,
  status: z.string(), ownership: z.enum(['store', 'manual', 'external']),
  enabled: z.boolean().optional(), installed_at: optString, last_task_id: optString,
  available_version: optString, restart_required: z.boolean().optional(), kinds: z.array(kind).default([]),
  source_state: sourceState.optional(),
  binding_scope: scope.optional(), bound_user: z.string().nullish(), revision: count.optional(),
  can_manage: z.boolean().optional(), component_count: count.optional(), needs_materialization: z.boolean().optional(),
  reference_status: optString, unavailable_reason: z.string().nullish(),
})
const referenceCandidate = z.object({
  binding_id: z.string(), binding_revision: z.number().int().positive(), binding_scope: scope,
  version: z.string(), status: z.string(), referenceable: z.boolean(),
  component_count: count, unavailable_reason: z.string().nullish(),
})
const packageReference = key.extend({
  name: z.string(), default_binding_id: z.string().nullable(), candidates: z.array(referenceCandidate).nonempty(),
})
const source = z.object({
  id: z.string(), name: z.string(), url: z.string(), enabled: z.boolean(),
  status: optString, last_error: optString, package_count: count.optional(),
  last_successful_at: z.string().nullish(), has_snapshot: z.boolean().optional(), partial: z.boolean().optional(),
})
const sourceInput = source.pick({ name: true, url: true, enabled: true })
const refreshResults = z.object({
  results: z.array(z.object({
    source_id: z.string(), source: source.optional(),
    outcome: z.enum(['refreshed', 'failed', 'skipped', 'busy', 'in_progress', 'changed']),
  })),
})
const installerAgent = z.object({
  name: z.string(), eligible: z.boolean(), reason: optString, model: optString, version: optString,
  execution: optString, tools: strings.default([]),
  input_schema: z.record(z.string(), z.unknown()).optional(),
  output_schema: z.record(z.string(), z.unknown()).optional(),
})
const settings = z.object({ enhanced_installer_enabled: z.boolean().optional(), agent_name: z.string(), default_agent_name: z.string(), agents: z.array(installerAgent) })
const stats = z.object({
  succeeded: count, failed: count, cancelled: count, updates: count,
  queue_peak: count, average_duration_seconds: z.number().nonnegative().optional(),
})
const diagnostics = z.object({ checks: z.array(z.object({ name: z.string(), status: z.string(), detail: optString, suggestion: optString })) })
const backupPreview = z.object({ preview_id: z.string(), version: z.union([z.string(), z.number()]).optional(), changes: strings, conflicts: strings })

export type Kind = z.infer<typeof kind>
export type Scope = z.infer<typeof scope>
export type CatalogEntry = z.infer<typeof catalogEntry>
export type PackageDetail = z.infer<typeof detailSchema>
export type Preview = z.infer<typeof previewSchema>
export type Questions = z.infer<typeof questions>
export type Question = z.infer<typeof question>
export type Task = z.infer<typeof taskSchema>
export type Binding = z.infer<typeof binding>
export type Source = z.infer<typeof source>
export type SourceInput = z.infer<typeof sourceInput>
export type RefreshResults = z.infer<typeof refreshResults>['results']
export type Settings = z.infer<typeof settings>
export type Stats = z.infer<typeof stats>
export type Diagnostics = z.infer<typeof diagnostics>
export type BackupPreview = z.infer<typeof backupPreview>
export type PackageReference = z.infer<typeof packageReference>
export type ReferenceCandidate = z.infer<typeof referenceCandidate>
type Answer = string | number | boolean | string[]
export interface ConfirmTask {
  preview_id: string
  request_id: string
  answers: Record<string, Answer>
  secret_answers: Record<string, string>
  authorize_setup?: boolean
  keep_data?: boolean
}
export interface CatalogFilters {
  q: string
  kinds: Kind[]
  tags: string[]
  sort: 'relevance' | 'updated' | 'downloads' | 'name'
  source: '' | z.infer<typeof sourceTrust>
  compatible: boolean
  page: number
}

const segment = encodeURIComponent
const base = (user: string) => `/api/users/${segment(user)}/store`
const packagePath = (sourceId: string, packageId: string) => `/packages/${segment(sourceId)}/${segment(packageId)}`
const bindingPath = (id: string) => `/installations/${segment(id)}`
const taskPath = (id: string) => `/tasks/${segment(id)}`
const sourcePath = (id: string) => `/sources/${segment(id)}`
const json = (method: string, body?: unknown): RequestInit => body == null
  ? { method }
  : { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
const upload = (file: File): RequestInit => {
  const body = new FormData()
  body.append('file', file)
  return { method: 'POST', body }
}
async function read<T extends z.ZodType>(user: string, path: string, schema: T, init?: RequestInit): Promise<z.output<T>> {
  const data = await requestJson<unknown>(base(user) + path, init)
  const result = schema.safeParse(data)
  if (!result.success) throw new ApiError('market_response_invalid', 502, 'market_response_invalid')
  return result.data
}
const receipt = z.object({ ok: z.literal(true) })
const execute = (user: string, path: string, init: RequestInit) => read(user, path, receipt, init)

export const marketKey = (user: string) => ['market', user] as const
export const tasksKey = (user: string) => [...marketKey(user), 'tasks'] as const
export const packageReferencesKey = (user: string) => [...marketKey(user), 'package-references'] as const
export const marketUnavailable = (error: unknown) => error instanceof ApiError
  && (error.status === 501 || (error.status === 404
    && (error.code === 'request_failed' || (error.code === 'not_found' && error.message === '接口不存在'))))
export const packageNoLongerListed = (error: unknown) => error instanceof ApiError
  && error.code === 'package_not_found'
const errorLabels: Record<string, string> = {
  queue_full: '安装队列已满，请稍后重试。',
  invalid_answers: '答案未通过服务端校验。',
  target_conflict: '安装目标有冲突，未继续执行。',
  permission_changed: '权限已变化，请重新预览并确认。',
  checksum_mismatch: '安装包摘要不符。',
  incompatible_version: '不兼容当前 Kemo。',
  market_response_invalid: '市场接口返回了无法识别的数据。',
}
export function marketError(error: unknown) {
  if (marketUnavailable(error)) return t('当前服务未接通能力市场接口。')
  if (error instanceof ApiError && errorLabels[error.code]) return t(errorLabels[error.code])
  if (error instanceof ApiError && error.status < 500 && !['request_failed', 'invalid_request'].includes(error.code)) return error.message
  return t('市场请求失败，请重试。')
}
export function httpUrl(value?: string) {
  if (!value) return undefined
  try {
    const url = new URL(value)
    return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password ? url.href : undefined
  } catch {
    return undefined
  }
}

export function getCatalog(user: string, filter: CatalogFilters, signal: AbortSignal) {
  const params = new URLSearchParams({ sort: filter.sort, page: String(filter.page), page_size: '18' })
  if (filter.q) params.set('q', filter.q)
  if (filter.kinds.length) params.set('kinds', filter.kinds.join(','))
  for (const tag of filter.tags) params.append('tags', tag)
  if (filter.source) params.set('source', filter.source)
  if (filter.compatible) params.set('compatible', 'true')
  return read(user, `/catalog?${params}`, z.object({
    packages: z.array(catalogEntry), total: count, total_pages: count,
    source_errors: z.array(z.object({ source_id: z.string(), source_name: optString, message: z.string(), status: optString })).default([]),
  }), { signal })
}
export const getPackage = (user: string, sourceId: string, id: string, signal: AbortSignal) =>
  read(user, packagePath(sourceId, id), detailSchema, { signal })
export const getMethod = (user: string, item: CatalogEntry, signal: AbortSignal) =>
  read(user, `${packagePath(item.source_id, item.id)}/method?version=${segment(item.version)}`,
    z.object({ text: z.string(), sha256: z.string() }), { signal })
export const previewPackage = (user: string, item: CatalogEntry, install_scope: Scope, binding_scope: Scope = 'user') =>
  read(user, `${packagePath(item.source_id, item.id)}/preview`, previewSchema,
    json('POST', { version: item.version, install_scope, ...(binding_scope === 'user' ? {} : { binding_scope }) }))
export const previewLocal = (user: string, file: File, bindingScope: Scope = 'user') =>
  read(user, '/packages/local/preview' + (bindingScope === 'user' ? '' : `?binding_scope=${segment(bindingScope)}`), previewSchema, upload(file))
export const previewBinding = (user: string, id: string, action: 'update' | 'uninstall' | 'repair') =>
  read(user, `${bindingPath(id)}/preview-${action}`, previewSchema, json('POST'))
export const previewMaterialization = (user: string, id: string) =>
  read(user, `/package-bindings/${segment(id)}/materialize/preview`, previewSchema, json('POST'))
export const getPackageReferences = (user: string, signal: AbortSignal) =>
  read(user, '/package-references', z.object({ packages: z.array(packageReference) }), { signal })
export const confirmTask = (user: string, input: ConfirmTask) =>
  read(user, '/tasks', z.object({ store_task_id: z.string() }), json('POST', input))
export const getTasks = (user: string, signal: AbortSignal) => read(user, '/tasks', z.object({
  tasks: z.array(taskSchema), queue_active: z.boolean(),
  has_successful_records: z.boolean().optional(),
}), { signal })
export const taskAction = (user: string, id: string, action: 'cancel' | 'retry') =>
  execute(user, `${taskPath(id)}/${action}`, json('POST'))
export const clearTask = (user: string, id: string) => execute(user, taskPath(id), json('DELETE'))
export const clearSuccessfulTasks = (user: string) => execute(user, '/tasks/succeeded', json('DELETE'))
export const previewRetry = (user: string, id: string) =>
  read(user, `${taskPath(id)}/preview-retry`, previewSchema, json('POST'))
export const getBindings = (user: string, signal: AbortSignal) =>
  read(user, '/installations', z.object({ installations: z.array(binding), restart_required: z.boolean().optional() }), { signal })
export const getFavorites = (user: string, signal: AbortSignal) => read(user, '/favorites', z.object({
  favorites: z.array(key.extend({ package: catalogEntry.optional(), source_state: sourceState.optional() })),
}), { signal })
export const setFavorite = (user: string, item: Pick<CatalogEntry, 'id' | 'source_id'>, saved: boolean) =>
  execute(user, saved ? `/favorites/${segment(item.source_id)}/${segment(item.id)}` : '/favorites',
    saved ? json('DELETE') : json('POST', { source_id: item.source_id, package_id: item.id }))
export const getSources = (user: string, signal: AbortSignal) =>
  read(user, '/sources', z.object({ sources: z.array(source) }), { signal })
export const refreshSources = (user: string, force: boolean) =>
  read(user, force ? '/sources/refresh' : '/sources/refresh-due', refreshResults, json('POST'))
export const saveSource = (user: string, input: SourceInput, id?: string) =>
  execute(user, id ? sourcePath(id) : '/sources', json(id ? 'PATCH' : 'POST', input))
export const sourceAction = (user: string, id: string, action: 'refresh' | 'remove') =>
  execute(user, action === 'refresh' ? `${sourcePath(id)}/refresh` : sourcePath(id), json(action === 'refresh' ? 'POST' : 'DELETE'))
export const getSettings = (user: string, signal: AbortSignal) => read(user, '/settings', settings, { signal })
export const saveSettings = (user: string, agent_name: string, enhanced_installer_enabled?: boolean) =>
  execute(user, '/settings', json('PUT', { agent_name, enhanced_installer_enabled }))
export const continueSetup = (user: string, task: string, attempt: number, reconciled: boolean) =>
  execute(user, `${taskPath(task)}/continue-setup`, json('POST', { attempt, reconciled, authorize_setup: true }))
export const getStats = (user: string, signal: AbortSignal) => read(user, '/stats', stats, { signal })
export const getDiagnostics = (user: string, signal: AbortSignal) => read(user, '/diagnostics', diagnostics, { signal })
export const exportBackup = (user: string) => read(user, '/backup/export', z.object({ relative_path: z.string() }), json('POST'))
export const previewBackup = (user: string, file: File) => read(user, '/backup/preview', backupPreview, upload(file))
export const importBackup = (user: string, preview_id: string) => execute(user, '/backup/import', json('POST', { preview_id }))
