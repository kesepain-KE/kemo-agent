import type { CronTaskSummary, TasksResponse } from './taskTypes'

export type RuntimeHealth = 'healthy' | 'warning' | 'error' | 'offline'

export type ContextCompressionMode = 'fixed_ratio' | 'soft_limit' | 'auto'

export interface ContextCompressionPolicy {
  mode: ContextCompressionMode
  scope: 'default' | 'session' | 'run'
  run_id?: string
  manual_limit?: number
  decision_status?: 'initial' | 'applied' | 'adjusted' | 'fallback' | 'stale' | 'no_room' | 'rearmed'
  decision_reason?: string
}

export interface RuntimeStatusResponse {
  schema_version: number
  included_sections?: string[]
  storage?: {
    databases: {
      key: 'history' | 'memory' | 'agents' | 'plans' | 'usage' | 'logs'
      state: 'available' | 'missing' | 'unavailable'
      main_bytes: number | null
      wal_bytes: number | null
    }[]
    total_bytes: number | null
    disk_free_bytes: number | null
    rss_bytes: number | null
    read_bytes: number | null
    write_bytes: number | null
    process_started_at: number | null
  } | null
  generated_at: string
  user: string
  session_id: string
  api: {
    type: string
    base_url: string
    model: string
    thinking_effort: string
    configured: boolean
    credential_source: string
    stream?: boolean
    timeout?: number
    context_tokens?: number
    input_modalities?: string[]
    agent_models?: Record<string, string>
    multimodal_models?: Record<string, string>
    multimodal_routing?: Record<string, string>
  }
  context: {
    selected: boolean
    available?: boolean
    used_tokens: number
    max_tokens: number
    percent: number
    engine: 'cardstream'
    cards_active: number
    last_seq: number
    integration_count: number
    active_integrations: number
    view_epoch: number
    compression_threshold: number | null
    source: string
  }
  tokens: {
    date: string
    timezone: string
    sent_tokens: number
    received_tokens: number
    total_tokens: number
    cached_tokens: number
    cache_rate: number
    request_count: number
    estimated: boolean
    trend: number[]
    cache_base?: number
    tool_count?: number
    reasoning_tokens?: number
    estimated_count?: number
    unknown_count?: number
    start?: string
    unit?: 'hour' | 'day' | 'month' | 'year'
    labels?: string[]
    hourly?: Array<{
      cache_base?: number
      tool_count?: number
      sent_tokens: number
      received_tokens: number
      cached_tokens: number
      request_count: number
    }>
  }
  prompt: {
    content: string
    total_chars: number
    estimated_tokens: number
    components: Array<{
      id: string
      name: string
      state: 'injected' | 'empty' | 'truncated' | 'error' | string
      chars: number
      tokens: number
      source_files: string[]
      injected_items: number
      original_items: number
    }>
  }
  components: {
    sense: Array<{
      id: string
      name: string
      health: RuntimeHealth
      state: string
      description: string
      updated_at: string | number | null
    }>
    expand: Array<{
      id: string
      name: string
      scope: string
      health: RuntimeHealth
      state: string
      description: string
      updated_at: string | number | null
    }>
  }
  memory: {
    updated_today: number
    upgraded_today: number
    upgrade_tracking: 'system_cron_log' | 'not_available' | string
    updates: Array<{
      id: string
      filename: string
      tier: string
      weight: number
      updated_at: string
      upgraded: boolean | null
      from_tier: string
      to_tier: string
    }>
  }
  tasks: {
    summary: TasksResponse['summary']
    items: Array<{
      id: string
      kind: 'plan' | 'cron' | string
      title: string
      status: string
      next_run_at: string
      trigger: string
      updated_at: string
    }>
  }
  system_cron: {
    tracking: 'execution_log' | 'task_state' | string
    pending_confirmation_count?: number
    user_retry_stats?: {
      sample_size: number
      retry_attempts: number
      timeout_retries: number
      retry_success_rate: number | null
    } | null
    tasks: CronTaskSummary[]
    executions: Array<{
      id: string
      task_id: string
      title: string
      executed_at: string
      status: string
      duration_ms: number
      result: Record<string, unknown>
      error: { type?: string; message?: string } | null
      source: 'execution_log' | 'task_state' | string
    }>
  }
  message_routes: {
    summary: {
      total_bindings: number
      total_transports: number
      running_transports: number
      stopped_transports: number
      error_transports: number
      connected_transports: number
      temporary_files: number
      today_logs: number
    }
    routes: Array<{
      id: string
      name: string
      platform: string
      health: RuntimeHealth
      state: string
      latency_ms: number | null
      last_check: string | null
      description: string
    }>
  }
  runtime_host: {
    state: string
    components: Record<string, { name?: string; kind?: string; state?: string; last_error?: unknown }>
  }
  congestion: {
    provider: {
      active_requests: number
      max_requests: number
      available_requests: number
      waiting_estimate: number
    }
    web: {
      active_chats: number
      max_chats: number
      pending_chats: number
      max_pending: number
    }
    message_router: {
      active_workers: number
      max_workers: number
      queued_messages: number
      max_queued: number
    }
  }
}

export type UsagePeriod = 'today' | '7d' | '30d' | 'year' | 'all'
export type UsageDimension = 'session' | 'turn' | 'agent' | 'task' | 'tool' | 'call' | 'model' | 'purpose' | 'request'
export type UsageFilters = Partial<Record<Exclude<UsageDimension, 'request'>, string>>
export interface UsageEntry {
  id: string
  title?: string
  source?: string
  session_id?: string
  last_seen: string
  integration_id?: string
  task_id?: string
  call_key?: string
  reasoning_tokens?: number
  model?: string
  agent?: string
  purpose?: string
  tool?: string
  kind?: string
  state?: string
  sent_tokens: number
  received_tokens: number
  cached_tokens: number
  total_tokens: number
  cache_base: number
  cache_rate: number
  request_count: number
  tool_count: number
  estimated_count: number
  unknown_count: number
}
export interface UsageReport {
  tokens: RuntimeStatusResponse['tokens']
  period: UsagePeriod
  dimension: UsageDimension
  rows: UsageEntry[]
  page: number
  page_size?: number
  more: boolean
  retention_days: number
}
