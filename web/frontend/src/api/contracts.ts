import { z } from 'zod'

export const userDecisionSchema = z.object({
  decision_id: z.string(), integration_id: z.string(),
  title: z.string(), question: z.string(),
  options: z.array(z.object({
    id: z.string(), label: z.string(), description: z.string().optional(),
    recommended: z.boolean().optional(),
  })),
  mode: z.enum(['wait', 'async']),
  status: z.enum(['pending', 'answered', 'expired', 'resolved_by_agent', 'cancelled']),
  created_at: z.number().finite(), expires_at: z.number().finite(),
  answer: z.object({ option_id: z.string(), text: z.string(), custom: z.boolean() }).nullable(),
  resolution: z.string(),
})
export const decisionsSchema = z.object({
  user: z.string(), source: z.string(), session_id: z.string(),
  enabled: z.boolean(), revision: z.number().int().nonnegative(), decisions: z.array(userDecisionSchema),
})

const todoEvidence = z.object({
  check: z.string(), tool: z.literal('shell'), call_id: z.string(), execution_id: z.string(),
  seq: z.number().int().positive(), exit_code: z.literal(0),
})
export const todoBoardSchema = z.object({
  run_id: z.string(), integration_id: z.string(), goal: z.string(),
  goal_revision: z.number().int().positive(), revision: z.number().int().nonnegative(),
  mode: z.enum(['assisted', 'strict']), needs_review: z.boolean(), finished: z.boolean(),
  run_status: z.string(), gate_reason: z.string().nullable(),
  waiting_for_guidance: z.boolean(), end_reason: z.string().nullable(),
  items: z.array(z.object({
    id: z.string(), title: z.string(), required: z.boolean(),
    status: z.enum(['pending', 'in_progress', 'completed', 'blocked', 'skipped', 'cancelled', 'superseded']),
    reason: z.string(), verification: z.enum(['passed', 'unverified']), evidence: z.array(todoEvidence),
  })),
})
export const todoResponseSchema = z.object({ board: todoBoardSchema.nullable() })

const cardCount = z.number().int().nonnegative()
const summaryCardSchema = z.object({
  card_id: z.string(), seq: cardCount, view_revision: cardCount, compression_stage: cardCount,
  view_tokens: cardCount, covered_through_seq: cardCount, absorbed_count: cardCount,
  retained_user_seqs: z.array(cardCount), created_at: z.string().nullable(),
  format: z.enum(['markdown', 'json']), checkpoint_text: z.string(),
})
export const sessionSummarySchema = z.object({
  session_id: z.string(), source: z.string(), has_summary: z.boolean(),
  summary: summaryCardSchema.nullable(),
  context_stats: z.object({
    active_tokens: cardCount, active_cards: cardCount, last_seq: cardCount, view_epoch: cardCount,
  }),
}).refine(value => value.has_summary === (value.summary !== null), { path: ['has_summary'] })

const object = z.object({}).passthrough()
const number = z.number().finite()
const counts = z.record(z.string(), number)
const progress = z.object({ completed: number, total: number, percent: number }).passthrough()
const step = z.object({ step_id: z.string(), title: z.string(), status: z.string(),
  depends_on: z.array(z.string()) }).passthrough()
const plan = z.object({ plan_id: z.string(), title: z.string(), status: z.string(),
  revision: number, source: z.string(), session_id: z.string(),
  progress, steps: z.array(step) }).passthrough()
export const tasksSchema = z.object({
  user: z.string(), summary: z.object({ active_plans: number, waiting_plans: number,
    enabled_crons: number, completed_plans: number }).passthrough(),
  plans: z.array(plan), cron_tasks: z.array(object), executions: z.array(object),
}).passthrough()
export const runtimeSchema = z.object({
  user: z.string(),
  storage: z.object({
    databases: z.array(z.object({
      key: z.enum(['history', 'memory', 'agents', 'plans', 'usage', 'logs']),
      state: z.enum(['available', 'missing', 'unavailable']),
      main_bytes: number.nullable(), wal_bytes: number.nullable(),
    })),
    total_bytes: number.nullable(), disk_free_bytes: number.nullable(), rss_bytes: number.nullable(),
    read_bytes: number.nullable(), write_bytes: number.nullable(), process_started_at: number.nullable(),
  }).nullish(),
  api: z.object({ type: z.string(), model: z.string(), configured: z.boolean() }).passthrough(),
  context: z.object({ percent: number, used_tokens: number, max_tokens: number }).passthrough(),
  tokens: z.object({ date: z.string(), timezone: z.string(), sent_tokens: number,
    received_tokens: number, total_tokens: number, cached_tokens: number,
    cache_rate: number, request_count: number, estimated: z.boolean(), trend: z.array(number),
    hourly: z.array(z.object({ sent_tokens: number, received_tokens: number, cached_tokens: number,
      request_count: number }).passthrough()).optional() }).passthrough(),
  prompt: z.object({ content: z.string(), total_chars: number, estimated_tokens: number,
    components: z.array(z.object({ id: z.string(), name: z.string(), state: z.string(),
      chars: number, tokens: number, source_files: z.array(z.string()),
      injected_items: number, original_items: number }).passthrough()) }).passthrough(),
  message_routes: z.object({ summary: z.object({ connected_transports: number,
    total_transports: number }).passthrough(), routes: z.array(object) }).passthrough(),
  system_cron: z.object({ tracking: z.string(), tasks: z.array(object), executions: z.array(object) }).passthrough(),
  congestion: z.object({
    provider: z.object({ active_requests: number, max_requests: number,
      available_requests: number, waiting_estimate: number }).passthrough(),
    web: z.object({ active_chats: number, max_chats: number,
      pending_chats: number, max_pending: number }).passthrough(),
    message_router: z.object({ active_workers: number, max_workers: number,
      queued_messages: number, max_queued: number }).passthrough(),
  }).passthrough(),
}).passthrough()
const usageReportSchema = z.object({
  period: z.enum(['today', '7d', '30d', 'year', 'all']),
  dimension: z.enum(['session', 'turn', 'agent', 'task', 'tool', 'call', 'model', 'purpose', 'request']),
  page: z.number().int().positive(), page_size: z.number().int().positive().optional(), more: z.boolean(), retention_days: cardCount,
  tokens: runtimeSchema.shape.tokens.extend({
    start: z.string(), labels: z.array(z.string()), unit: z.enum(['hour', 'day', 'month', 'year']),
    cache_base: cardCount, tool_count: cardCount, unknown_count: cardCount,
  }).refine(v => v.labels.length === v.trend.length && (!v.hourly || v.hourly.length === v.trend.length)),
  rows: z.array(z.object({
    id: z.string(), last_seen: z.string(), sent_tokens: cardCount, received_tokens: cardCount,
    total_tokens: cardCount, cached_tokens: cardCount, cache_base: cardCount, cache_rate: number,
    request_count: cardCount, tool_count: cardCount, estimated_count: cardCount, unknown_count: cardCount,
    reasoning_tokens: cardCount.optional(), title: z.string().optional(), source: z.string().optional(),
    session_id: z.string().optional(), integration_id: z.string().optional(), task_id: z.string().optional(),
    agent: z.string().optional(), tool: z.string().optional(), model: z.string().optional(),
    call_key: z.string().optional(), purpose: z.string().optional(), state: z.string().optional(),
  }).passthrough()),
})
export const knowledgeSchema = z.object({
  roots: z.array(z.object({ scope: z.string(), relative_path: z.string(), absolute_path: z.string(), active_for_main_agent: z.boolean() })),
  directories: z.array(z.object({ scope: z.string(), relative_path: z.string(), name: z.string(), updated_at: number })),
  user: z.string(), summary: z.object({ documents: number, user_documents: number,
    shared_documents: number, global_documents: number }).passthrough(),
  documents: z.array(z.object({ scope: z.string(), relative_path: z.string(),
    title: z.string(), size: number, updated_at: number, active_for_main_agent: z.boolean() }).passthrough()),
}).passthrough()
export const memorySchema = z.object({ user: z.string(), summary: counts, items: z.array(object) }).passthrough()
const sourceOffset = z.number().int().nonnegative().nullable()
const memorySourcesSchema = z.object({
  memory_ref: z.string(),
  filename: z.string(),
  tier: z.enum(['seven_days', 'one_month', 'half_year', 'permanent']),
  status: z.enum(['available', 'no_registration', 'sources_unavailable']),
  has_sources: z.boolean(),
  total_archives: z.number().int().nonnegative(),
  next_offset: sourceOffset,
  archives: z.array(z.object({
    archive_id: z.string(), source: z.string(), session_id: z.string(), archive_date: z.string(),
    card_attribution_unresolved: z.boolean(), next_card_offset: sourceOffset,
    cards: z.array(z.object({
      card_id: z.string(), seq: z.number().int().positive(), role: z.enum(['user', 'assistant']),
      raw_kind: z.enum(['user_text', 'agent_text']), raw_level: z.enum(['initial', 'guidance', 'interim', 'final']),
      evidence_date: z.string(),
    }).strict()),
  }).strict()),
}).strict()

export type MemorySourcesResponse = z.infer<typeof memorySourcesSchema>

/** Endpoint contracts validate before a page can dereference response fields.
 * Unknown optional extension fields are preserved, never synthesized as data. */
export function validateApiResponse(path: string, value: unknown): unknown {
  const pathname = path.split('?')[0]
  const schema = pathname.endsWith('/runtime/status') ? runtimeSchema
    : pathname.endsWith('/runtime/tokens') ? usageReportSchema
    : /\/users\/[^/]+\/tasks$/.test(pathname) ? tasksSchema
    : /\/users\/[^/]+\/knowledge$/.test(pathname) ? knowledgeSchema
    : pathname.endsWith('/memory/summary') ? memorySchema
    : pathname.endsWith('/memory/sources') ? memorySourcesSchema
    : /\/sessions\/[^/]+\/decisions$/.test(pathname) ? decisionsSchema
    : /\/sessions\/[^/]+\/todo$/.test(pathname) ? todoResponseSchema
    : /\/sessions\/[^/]+\/summary-card$/.test(pathname) ? sessionSummarySchema
    : /\/decisions\/[^/]+\/answer$/.test(pathname) ? z.object({ decision: userDecisionSchema })
    : undefined
  if (!schema) return value
  const parsed = schema.safeParse(value)
  if (!parsed.success) {
    const fields = parsed.error.issues.map(issue => issue.path.join('.')).join(', ')
    // Do not include response values (may contain private user content).
    throw new Error(`API response contract mismatch (${pathname}): ${fields}`)
  }
  return parsed.data
}
