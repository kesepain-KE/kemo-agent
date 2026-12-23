import type { ChatItem, PlanSummary } from '../types/api'

export const terminalPlanStatuses = new Set(['completed', 'failed', 'rejected', 'cancelled'])

export function selectDockedPlan(plans: PlanSummary[]) {
  return [...plans].reverse().find((plan) => !terminalPlanStatuses.has(plan.status))
}

export function isConversationBoundary(item: ChatItem) {
  return item.kind === 'execution_marker'
    || item.kind === 'retry_boundary'
    || item.kind === 'message' && item.role === 'user'
}

function containingBoundaryId(items: ChatItem[], itemIndex: number) {
  for (let index = itemIndex; index >= 0; index -= 1) {
    if (isConversationBoundary(items[index])) return items[index].id
  }
  return null
}

function boundaryEndIndex(items: ChatItem[], boundaryId: string | null) {
  const start = boundaryId === null
    ? -1
    : items.findIndex((item) => item.id === boundaryId)
  for (let index = start + 1; index < items.length; index += 1) {
    if (isConversationBoundary(items[index])) return index
  }
  return items.length
}

export function archiveTerminalPlansInConversation(
  items: ChatItem[],
  plans: PlanSummary[],
) {
  let result = [...items]
  const latestPlans = new Map<string, PlanSummary>()
  for (const plan of plans) {
    const current = latestPlans.get(plan.plan_id)
    if (!current || plan.revision >= current.revision) latestPlans.set(plan.plan_id, plan)
  }
  for (const plan of latestPlans.values()) {
    if (!terminalPlanStatuses.has(plan.status)) continue
    const matchingIndexes = result
      .map((item, index) => item.kind === 'task_plan' && item.plan.plan_id === plan.plan_id ? index : -1)
      .filter((index) => index >= 0)
    const executionMarker = [...result]
      .reverse()
      .find((item) => item.kind === 'execution_marker' && item.planId === plan.plan_id)
    const boundaryId = executionMarker?.id
      ?? (matchingIndexes.length ? containingBoundaryId(result, matchingIndexes.at(-1)!) : undefined)
    if (boundaryId === undefined) continue

    result = result.map((item) => item.kind === 'task_plan' && item.plan.plan_id === plan.plan_id
      ? { ...item, plan, presentation: 'reference' as const }
      : item)
    const insertionIndex = boundaryEndIndex(result, boundaryId)
    result.splice(insertionIndex, 0, {
      id: `terminal_task_plan_${plan.plan_id}_${boundaryId ?? 'opening'}`,
      kind: 'task_plan',
      plan,
      presentation: 'record',
    })
  }
  return result
}

type GuidanceItem = Extract<ChatItem, { kind: 'guidance' }>

type AssistantMessageItem = Extract<ChatItem, { kind: 'message' }>
type UsageItem = Extract<ChatItem, { kind: 'usage' }>
type TaskPlanItem = Extract<ChatItem, { kind: 'task_plan' }>

function currentRetryAttemptItems(items: ChatItem[]) {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    const item = items[index]
    if (item.kind === 'retry_boundary' && item.phase === 'active') {
      return items.slice(index + 1)
    }
  }
  return items
}

export function partitionAssistantTurnItems(items: ChatItem[]) {
  const currentAttempt = currentRetryAttemptItems(items)
  const assistantMessages = currentAttempt.filter(
    (item): item is AssistantMessageItem => item.kind === 'message' && item.role === 'assistant',
  )
  return {
    assistantMessages,
    finalAssistantMessage: [...assistantMessages].reverse().find((item) => item.level === 'final' && item.content.trim()),
    usageItems: currentAttempt.filter((item): item is UsageItem => item.kind === 'usage'),
    planItems: currentAttempt.filter(
      (item): item is TaskPlanItem => item.kind === 'task_plan' && item.presentation !== 'reference',
    ),
    finalizedGuidance: currentAttempt.filter(
      (item): item is GuidanceItem => item.kind === 'guidance' && Boolean(item.finalized),
    ),
  }
}
