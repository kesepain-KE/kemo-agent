import type { ChatItem, HistoryResponse, MediaArtifact } from '../types/api'
import { packageReferencesFromHistory } from '../components/capabilityReferences'
import { extractPlanSummary } from './planSummary'
import { HISTORY_PAGE_SIZE } from './chatRunSupport'

// The snapshot watermark counts RAW records, not replies. Keep refetches
// on the same projection as the initial restore, including pending calls.
export const historyHeadOptions = (before?: number) => before === undefined
  ? { limit: HISTORY_PAGE_SIZE, view: 'turns' as const }
  : { limit: 100, before, view: 'recovery' as const }

const PLAN_EXECUTION_PROMPTS = new Set(['【任务计划连续执行】', '【任务计划自动执行】'])

export const chatHistoryKey = (user: string, sessionId: string, before?: number) =>
  before === undefined ? ['history', user, sessionId] : ['history', user, sessionId, 'at', before]

export function shouldPrefetchEarlierHistory(
  activeRound: number,
  firstLoadedRound: number,
  hasEarlierHistory: boolean,
  leadRounds = 2,
) {
  return hasEarlierHistory
    && activeRound > 0
    && firstLoadedRound > 0
    && activeRound <= firstLoadedRound + Math.max(0, leadRounds)
}

function historyToolStatus(status: string): Extract<ChatItem, { kind: 'tool' }>['status'] {
  if (status === 'timed_out_running') return 'still_running'
  if (status === 'running') return 'running'
  if (status === 'cancelling' || status === 'cancelled' || status === 'stop_exit_unconfirmed') return status
  if (status === 'handed_off') return 'handed_off'
  if (status === 'completed' || status === 'success' || status === 'duplicate_reused') return 'success'
  return 'error'
}
export function buildHistoryItems(
  history: HistoryResponse | undefined,
  liveIntegrationNumbers?: ReadonlySet<number>,
): ChatItem[] {
  const integrations = history?.integrations || []
  const metrics = new Map(integrations.map((item) => [item.integration_id, item]))
  const withdrawn = new Set(integrations.filter((item) => item.withdrawn).map((item) => item.integration_id))
  const result: ChatItem[] = []
  const byCard = new Map(integrations
    .flatMap((integration) => !integration.withdrawn && integration.initial_card ? [integration.initial_card] : [])
    .map((card) => [card.card_id, card]))
  for (const card of history?.pending_tools || []) {
    if (!withdrawn.has(card.integration_id)) byCard.set(card.card_id, card)
  }
  for (const card of history?.cards || []) {
    if (!withdrawn.has(card.integration_id)) byCard.set(card.card_id, card)
  }
  // Group late receipts with their original reply, preserving order within it.
  const groupedCards = new Map<string, HistoryResponse['cards']>()
  for (const card of [...byCard.values()].sort((left, right) => left.seq - right.seq)) {
    const group = groupedCards.get(card.integration_id)
    if (group) group.push(card)
    else groupedCards.set(card.integration_id, [card])
  }
  const cards = [...groupedCards.values()].flat()
  const lastInPage = new Map(cards.map((card) => [card.integration_id, card.seq]))
  const deferred = new Set<string>()
  const toolPositions = new Map<string, number>()
  const renderedArtifacts = new Set<string>()
  let activeReasoningPosition = -1
  const appendArtifacts = (artifacts: MediaArtifact[] | undefined, prefix: string) => {
    for (const artifact of artifacts || []) {
      const key = `${artifact.asset_id}\0${artifact.path}`
      if (renderedArtifacts.has(key)) continue
      renderedArtifacts.add(key)
      result.push({ id: `${prefix}_${renderedArtifacts.size}`, kind: 'media', artifact })
    }
  }

  for (const card of cards) {
    const message = card.message
    const selected = metrics.get(card.integration_id)
    const round = message?.integration_number ?? selected?.integration_number ?? 0
    if (liveIntegrationNumbers?.has(round)) continue
    const process = selected?.has_process && !deferred.has(card.integration_id)
      ? { id: `history_process_${card.integration_id}`, kind: 'history_process' as const,
        integrationId: card.integration_id, lastSeq: selected.last_seq } : undefined
    if (process) {
      deferred.add(card.integration_id)
      if (card.raw_level !== 'initial') result.push(process)
    }
    if (message?.role === 'user' && card.raw_level !== 'guidance') {
      activeReasoningPosition = -1
    }
    if (message?.role === 'user' && card.raw_level === 'guidance') {
      const detail = selected?.guidance_details?.find((item) => item.id === message.guidance_id)
      result.push({
        id: `history_guidance_${card.card_id}`, kind: 'guidance',
        guidanceId: message.guidance_id, content: message.content, attachments: message.attachments,
        status: detail?.ok === false || detail?.status === 'not_applied'
          ? 'not_applied' : card.seq <= (selected?.acknowledged_seq || 0)
            ? selected?.response_closed ? 'completed' : 'accepted'
            : selected?.response_closed ? 'not_applied' : 'queued',
        finalized: Boolean(selected?.response_closed),
      })
    } else if (message?.role === 'user') {
      const [heading, planLine] = message.content.split('\n', 2)
      const legacy = PLAN_EXECUTION_PROMPTS.has(heading) && /^计划 ID：(plan_[0-9a-f]{8})$/.exec(planLine || '')
      const planId = selected?.task_plan_stage === 'execution' ? selected.task_plan_id : legacy && legacy[1]
      if (planId) {
        result.push({ id: `history_execution_${round}`, kind: 'execution_marker', integrationNumber: round,
          planId })
      } else {
        result.push({ id: `history_${card.card_id}_user`, kind: 'message', role: 'user',
          integrationNumber: round, integrationId: card.integration_id, content: message.content, attachments: message.attachments,
          ...(message.capability_references?.length
            ? { packageReferences: packageReferencesFromHistory(message.content, message.capability_references) }
            : {}),
        })
        if (selected?.task_plan_stage === 'creation' && selected.task_plan_id) {
          result.push({ id: `plan_creation_${selected.task_plan_id}`, kind: 'plan_creation', planId: selected.task_plan_id })
        }
      }
    } else if (message?.role === 'assistant') {
      // Prefer structured reasoning items when the backend projected them.
      // Identity decides ownership here just like the live reducer; the flat
      // `reasoning` string stays as the fallback for older records.
      const items = message.reasoning_items?.length ? message.reasoning_items : undefined
      if (items) {
        for (const entry of items) {
          const content = entry.content || ''
          if (!content) continue
          const itemId = entry.item_id || ''
          const responseId = entry.response_id || ''
          let position = -1
          if (itemId && responseId) {
            for (let index = result.length - 1; index >= 0; index -= 1) {
              const candidate = result[index]
              if (candidate.kind !== 'reasoning') continue
              if (candidate.providerItemId !== itemId) continue
              if (candidate.providerResponseId !== responseId) continue
              position = index
              break
            }
          } else {
            const candidate = result[activeReasoningPosition]
            if (candidate?.kind === 'reasoning' && !candidate.providerItemId && !candidate.providerResponseId) {
              position = activeReasoningPosition
            }
          }
          if (position >= 0) {
            const existing = result[position]
            if (existing.kind !== 'reasoning') continue
            result[position] = { ...existing, content: existing.content + content }
          } else {
            activeReasoningPosition = result.length
            result.push({
              id: `history_reasoning_${card.card_id}_${result.length}`, kind: 'reasoning',
              content, streaming: false,
              providerItemId: itemId || undefined, providerResponseId: responseId || undefined,
              providerRequestId: entry.request_id || undefined,
            })
          }
        }
      } else if (message.reasoning) {
        const activeReasoning = result[activeReasoningPosition]
        if (activeReasoning?.kind === 'reasoning') {
          result[activeReasoningPosition] = {
            ...activeReasoning,
            content: activeReasoning.content + message.reasoning,
          }
        } else {
          activeReasoningPosition = result.length
          result.push({
            id: `history_reasoning_${card.card_id}`, kind: 'reasoning', content: message.reasoning, streaming: false,
          })
        }
      }
      if (message.content.trim()) {
        result.push({
          id: `history_${card.card_id}_assistant`, kind: 'message', role: 'assistant',
          content: message.content, level: card.raw_level || message.level,
        })
      }
      activeReasoningPosition = -1
    }
    if (process && card.raw_level === 'initial') result.push(process)
    const tool = card.tool
    if (tool) {
      const id = `history_tool_${tool.execution_id}`
      const item: ChatItem = { id, kind: 'tool', callId: tool.call_id, executionId: tool.execution_id, name: tool.name,
        ...(tool.detail_seq ? { historyDetail: { integrationId: card.integration_id, seq: tool.detail_seq } } : {}),
        status: historyToolStatus(tool.status), elapsedMs: tool.elapsed_ms,
        argumentsText: tool.arguments_text, argumentsTruncated: tool.arguments_truncated,
        resultText: tool.result_text, resultTruncated: tool.result_truncated, mediaInputs: tool.media_inputs }
      const position = toolPositions.get(id)
      if (position === undefined) {
        toolPositions.set(id, result.length)
        result.push(item)
      } else result[position] = item
      appendArtifacts(tool.artifacts, `history_tool_media_${tool.execution_id}`)
      if (!tool.result_truncated) {
        try {
          const plan = extractPlanSummary(JSON.parse(tool.result_text))
          if (plan) {
            const existing = result.findIndex((item) => item.kind === 'task_plan' && item.plan.plan_id === plan.plan_id)
            const planned: ChatItem = { id: `history_task_plan_${plan.plan_id}`, kind: 'task_plan', plan }
            if (existing < 0) result.push(planned)
            else result[existing] = planned
          }
        } catch { /* historical tool output need not be JSON */ }
      }
    }
    if (selected?.response_closed && (selected.has_process || selected.last_seq === card.seq)
      && lastInPage.get(card.integration_id) === card.seq) {
      appendArtifacts(selected.artifacts, `history_media_${card.integration_id}`)
      const total = selected.task_plan_total
      const usage = total?.usage ?? selected.usage
      result.push({
        id: `history_usage_${card.integration_id}`, kind: 'usage', planTotal: total ? true : undefined,
        integrationId: card.integration_id, hasTodo: selected.has_todo, runStatus: selected.status, usage,
        elapsedMs: total?.elapsed_ms ?? selected.elapsed_ms, toolCalls: selected.tool_calls, round,
        providerRequestCount: usage.provider_request_count === undefined
          ? undefined
          : Number(usage.provider_request_count),
      })
    }
  }
  return result
}

export function mergeHistoryAndLiveItems(historyItems: ChatItem[], liveItems: ChatItem[]): ChatItem[] {
  // A recovered call belongs to the durable prefix, but its receipt is in
  // the live tail. Patch it in place so parallel calls keep their order and
  // React preserves the open panel. Call IDs alone can repeat across turns.
  if (!liveItems.length) return historyItems
  const liveTools = new Map<string, Extract<ChatItem, { kind: 'tool' }>>()
  for (const item of liveItems) {
    if (item.kind === 'tool' && item.executionId) liveTools.set(item.executionId, item)
  }
  const matched = new Set<string>()
  const merged = !liveTools.size ? historyItems : historyItems.map(item => {
    if (item.kind !== 'tool' || !item.executionId) return item
    const live = liveTools.get(item.executionId)
    if (!live) return item
    matched.add(item.executionId)
    // Never let a snapshot's blank resultText or lazy lookup hide a new result.
    return { ...live, id: item.id, name: item.name, callId: item.callId,
      mediaInputs: live.mediaInputs ?? item.mediaInputs,
      ...(!live.arguments || !Object.keys(live.arguments).length ? {
        argumentsText: item.argumentsText, argumentsTruncated: item.argumentsTruncated,
      } : {}) }
  })
  const savedUsage = new Set(historyItems.flatMap(item =>
    item.kind === 'usage' && item.integrationId ? [item.integrationId] : []))
  return [
    ...merged,
    // Completed history is authoritative even when a recovered live tail survives
    // into the next round. Equal numbers from different integrations stay separate.
    ...liveItems.filter(item => {
      if (item.kind === 'tool' && item.executionId) return !matched.has(item.executionId)
      return item.kind !== 'usage' || !item.integrationId || !savedUsage.has(item.integrationId)
    }),
  ]
}

export function mergeHistoryPages(pages: HistoryResponse[] | undefined): HistoryResponse | undefined {
  return mergeChronologicalPages(pages?.slice().reverse())
}

// InfiniteQuery stores process pages oldest-first, unlike the outer chat window.
export function mergeChronologicalPages(pages: readonly HistoryResponse[] | undefined): HistoryResponse | undefined {
  if (!pages?.length) return undefined
  if (pages.length === 1) return pages[0]
  const ordered = pages
  const earliest = ordered[0]
  const latest = ordered[ordered.length - 1]
  const byCard = new Map(ordered.flatMap((page) => page.cards || []).map((card) => [card.card_id, card]))
  const byIntegration = new Map(ordered.flatMap((page) => page.integrations || [])
    .map((integration) => [integration.integration_id, integration]))
  const cards = [...byCard.values()].sort((left, right) => left.seq - right.seq)
  return {
    ...latest,
    messages: cards.flatMap((card) => card.message ? [card.message] : []),
    cards,
    integrations: [...byIntegration.values()],
    integration_traces: [...new Map(ordered.flatMap((page) => page.integration_traces)
      .map((trace) => [trace.integration_id, trace])).values()],
    pagination: {
      limit: latest.pagination?.limit ?? HISTORY_PAGE_SIZE,
      integration_count: latest.pagination?.integration_count ?? byIntegration.size,
      first_integration_number: earliest.pagination?.first_integration_number ?? 0,
      last_integration_number: latest.pagination?.last_integration_number ?? 0,
      has_more_before: earliest.pagination?.has_more_before ?? false,
      has_more_after: latest.pagination?.has_more_after ?? false,
      next_before: earliest.pagination?.next_before ?? null,
      cursor_unit: latest.pagination?.cursor_unit ?? 'raw_seq',
      total_cards: latest.pagination?.total_cards ?? byCard.size,
      first_seq: earliest.pagination?.first_seq ?? 0,
      last_seq: latest.pagination?.last_seq ?? 0,
    },
  }
}
