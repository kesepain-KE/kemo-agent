import type { ChatItem } from '../types/api'

export type ConversationBlock =
  | { id: string; kind: 'user'; item: Extract<ChatItem, { kind: 'message' }> }
  | { id: string; kind: 'assistant'; items: ChatItem[]; planId?: string; planTail?: true }

export function groupConversationItems(items: ChatItem[]): ConversationBlock[] {
  const blocks: ConversationBlock[] = []
  let activeAssistant: Extract<ConversationBlock, { kind: 'assistant' }> | null = null
  let currentUserId = 'opening'
  let assistantSequence = 0

  const flushAssistant = () => {
    if (activeAssistant?.items.some(item => item.kind !== 'execution_marker')) blocks.push(activeAssistant)
    activeAssistant = null
  }

  const assistant = () => {
    if (!activeAssistant) {
      assistantSequence += 1
      activeAssistant = { id: `assistant_turn_${currentUserId}_${assistantSequence}`, kind: 'assistant', items: [] }
    }
    return activeAssistant
  }
  const continuesPlan = (id: string) => id && activeAssistant?.planId === id

  for (const item of items) {
    if (item.kind === 'execution_marker') {
      if (!continuesPlan(item.planId)) {
        flushAssistant()
        currentUserId = item.id
        assistantSequence = 0
      }
      const block = assistant()
      block.planId = item.planId
      block.items.push(item)
      continue
    }
    if (item.kind === 'message' && item.role === 'user') {
      flushAssistant()
      currentUserId = item.id
      assistantSequence = 0
      blocks.push({ id: item.id, kind: 'user', item })
      continue
    }
    const block = assistant()
    if (item.kind === 'plan_creation') block.planId = item.planId
    block.items.push(item)
  }
  flushAssistant()
  const shownPlans = new Set<string>()
  for (let i = blocks.length - 1; i >= 0; i--) {
    const block = blocks[i]
    if (block.kind !== 'assistant' || !block.planId || shownPlans.has(block.planId)) continue
    shownPlans.add(block.planId)
    block.planTail = true
    block.id = `assistant_plan_${block.planId}`
  }
  return blocks
}

export type OutputItem = { item: ChatItem; reveal: boolean; toolBoundary?: string }

type OutputSection =
  | { kind: 'process'; items: OutputItem[] }
  | { kind: 'standalone'; entry: OutputItem }

export function groupAssistantOutput(items: ChatItem[], finalMessage?: ChatItem, revealItems?: readonly ChatItem[]): OutputSection[] {
  const sections: OutputSection[] = []
  let process: OutputItem[] | undefined
  let reasoning: { items: OutputItem[]; index: number } | undefined

  for (const item of items) {
    if (item.kind === 'execution_marker') {
      reasoning = undefined
      continue
    }
    if (item.kind === 'usage' || item.kind === 'subagent_progress'
      || item.kind === 'context_compression' || item.kind === 'plan_creation' || item.kind === 'guidance_handoff'
      || item.kind === 'guidance' && !item.finalized
      || item.kind === 'task_plan' && item.presentation === 'reference') continue
    const reveal = revealItems?.includes(item) ?? false

    if (item.kind === 'message') {
      if (item.role !== 'assistant' || !item.content.trim()) continue
      reasoning = undefined
    } else if (item.kind === 'retry_boundary') {
      // Keep a failed attempt's snapshot separate from the next attempt.
      reasoning = undefined
    } else if (item.kind === 'reasoning') {
      if (!item.content.trim()) continue
      const previous = reasoning?.items[reasoning.index]
      if (reasoning && previous?.item.kind === 'reasoning') {
        // Only presentation is grouped; the underlying Provider items keep their identities.
        reasoning.items[reasoning.index] = {
          ...previous,
          item: { ...previous.item, content: previous.item.content + '\n\n' + item.content,
            streaming: previous.item.streaming || item.streaming },
          reveal: previous.reveal || reveal,
        }
        continue
      }
    }
    if (item.kind === 'tool' && reasoning) reasoning.items[reasoning.index].toolBoundary = item.id

    if (item !== finalMessage && (item.kind === 'message' || item.kind === 'reasoning'
      || item.kind === 'tool' || item.kind === 'retry_boundary'
      || item.kind === 'guidance')) {
      if (!process) {
        process = []
        sections.push({ kind: 'process', items: process })
      }
      if (item.kind === 'reasoning') reasoning = { items: process, index: process.length }
      process.push({ item, reveal })
    } else {
      process = undefined
      sections.push({ kind: 'standalone', entry: { item, reveal } })
    }
  }
  return sections
}

const PARENTHETICAL = /（[^（）\r\n]*）|\([^()\r\n]*\)/g
const BACKEND_JUDGMENT = /(?:系统|后台).{0,24}(?:判定|拦截|分类|阻止)|(?:重复调用|相同调用).{0,24}(?:判定|拦截|拒绝|阻止|复用)|(?:duplicate_blocked|duplicate_reused|identical_call_blocked|retry_reuse_blocked)|(?:system|backend).{0,32}(?:classified|judged|blocked)|(?:duplicate|identical) (?:tool )?call.{0,24}(?:blocked|reused|rejected)/iu

export function stripBackendJudgmentAsides(text: string) {
  return text
    .replace(PARENTHETICAL, (aside) => BACKEND_JUDGMENT.test(aside) ? '' : aside)
    .replace(/[ \t]+\n/g, '\n')
    .replace(/\n[ \t]*\n(?:[ \t]*\n)+/g, '\n\n')
    .trim()
}
