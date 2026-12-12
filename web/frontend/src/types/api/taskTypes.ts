export interface PlanStepSummary {
  step_id: string
  title: string
  description: string
  status: string
  depends_on: string[]
  critical: boolean
  tool_name: string
  tool_arguments?: Record<string, unknown>
  result?: unknown
  error?: unknown
  started_at: string
  finished_at: string
}

export interface PlanSummary {
  plan_id: string
  title: string
  description: string
  status: string
  auto_accept: boolean
  approval_deadline?: number
  reminder: string
  source: string
  session_id: string
  current_step: string
  revision: number
  created_at: string
  updated_at: string
  progress: { completed: number; total: number; percent: number }
  steps: PlanStepSummary[]
}

export interface PlanMutationResponse {
  user: string
  plan: PlanSummary
  updated: boolean
  activated: boolean
  reason: 'auto_retry_on_fix' | 'auto_accept' | 'activation_disabled' | 'plan_not_failed' | 'reset_only' | string
  step_id?: string
  action?: string
}

export interface PlanRevisionSummary {
  plan_id: string
  revision: number
  note: string
  created_at: string
}

export interface PlanRevisionSnapshot {
  schema_version: number
  plan_id: string
  title: string
  description: string
  user: string
  source: string
  session_id: string
  status: string
  auto_accept: boolean
  reminder: string
  revision: number
  created_at: string
  updated_at: string
  current_step: string
  steps: Array<{
    step_id: string
    title: string
    description: string
    status: string
    depends_on: string[]
    tool_name?: string | null
    tool_arguments?: Record<string, unknown>
    critical: boolean
    result?: unknown
    error?: unknown
    started_at: string
    finished_at: string
  }>
}

export interface PlanRevisionsResponse {
  user: string
  plan_id: string
  revisions: PlanRevisionSummary[]
  total: number
}

export interface PlanRevisionResponse {
  user: string
  plan_id: string
  revision: number
  plan: PlanRevisionSnapshot
}

export interface PlanRollbackResponse {
  user: string
  plan_id: string
  target_revision: number
  plan: PlanSummary
  updated: boolean
}

export interface CronRetryPolicy {
  retry_max_retries: number
  retry_initial_seconds: number
  retry_max_seconds: number
  retry_on_timeout: boolean
}

export interface CronAttemptSummary {
  occurrence_id?: string
  attempt_id?: string
  run_attempt?: number
  next_retry_at?: string
  failure_category?: string
  failure_code?: string
  attempt_status?: string
}

export interface CronTaskSummary extends Partial<CronRetryPolicy> {
  task_id: string
  title: string
  user_defined: boolean
  status: string
  type: 'daily' | 'weekly' | 'monthly' | 'once' | 'recurring'
  time?: string
  times?: string[]
  weekdays?: number[]
  month_days?: number[]
  interval_seconds?: number
  start_date?: string
  end_date?: string
  max_runs?: number
  successful_runs?: number
  timeout?: number
  no_timeout?: boolean
  last_stop_reason?: string
  retry_at?: string
  retry_attempts?: number
  occurrence_id?: string
  attempt_id?: string
  last_failure?: { category: string; code: string; retry_exhausted: boolean }
  occurrences?: Array<{
    occurrence_id: string | null
    latest_at: string
    attempts: Array<CronAttemptSummary & { id: string; executed_at: string; status: string; duration_ms: number }>
  }>
  next_run_at: string
  latest_run_at: string
  created_at: string
  last_state: 'failed' | 'completed' | 'never' | string
  exec_mode?: string
  prompt?: string
}

export interface CronTaskDetailResponse {
  user: string
  cron_task: CronTaskSummary
}

export interface TasksResponse {
  user: string
  summary: {
    active_plans: number
    waiting_plans: number
    enabled_crons: number
    completed_plans: number
  }
  plans: PlanSummary[]
  cron_tasks: CronTaskSummary[]
  executions: Array<CronAttemptSummary & {
    kind: 'plan_step' | 'cron' | string
    user_defined?: boolean
    task_id: string
    title: string
    status: string
    updated_at: string
    result?: unknown
    error?: unknown
    record_id?: string
    duration_ms?: number
  }>
}

export type TaskCleanupCategory = 'plans' | 'crons' | 'executions'

export interface TaskCleanupPreview {
  user: string
  category: TaskCleanupCategory
  count: number
  items: Array<{ id: string; title: string; version: string }>
}

export interface TaskCleanupResult {
  user: string
  category: TaskCleanupCategory
  removed_count: number
  removed: string[]
  skipped: string[]
  errors: Array<{ id: string; message: string }>
}
