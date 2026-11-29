import type { ChatItem } from '../types/api'

type OutputSection =
  | { kind: 'process'; items: ChatItem[] }
  | { kind: 'standalone'; item: ChatItem }

export function groupAssistantOutput(items: ChatItem[], finalMessage?: ChatItem): OutputSection[] {
  const sections: OutputSection[] = []
  let process: ChatItem[] | undefined
  let reasoning: { items: ChatItem[]; index: number } | undefined

  for (const item of items) {
    if (item.kind === 'usage' || item.kind === 'subagent_progress'
      || item.kind === 'context_compression' || item.kind === 'execution_marker'
      || item.kind === 'guidance' && !item.finalized
      || item.kind === 'task_plan' && item.presentation === 'reference') continue

    if (item.kind === 'message') {
      if (item.role !== 'assistant' || !item.content.trim()) continue
      reasoning = undefined
    } else if (item.kind === 'retry_boundary') {
      // Keep a failed attempt's snapshot separate from the next attempt.
      reasoning = undefined
    } else if (item.kind === 'reasoning') {
      if (!item.content.trim()) continue
      const previous = reasoning?.items[reasoning.index]
      if (reasoning && previous?.kind === 'reasoning') {
        // Only presentation is grouped; the underlying Provider items keep their identities.
        reasoning.items[reasoning.index] = {
          ...previous, content: previous.content + '\n\n' + item.content,
          streaming: previous.streaming || item.streaming,
        }
        continue
      }
    }

    if (item !== finalMessage && (item.kind === 'message' || item.kind === 'reasoning'
      || item.kind === 'tool' || item.kind === 'retry_boundary'
      || item.kind === 'guidance' || item.kind === 'guidance_handoff')) {
      if (!process) {
        process = []
        sections.push({ kind: 'process', items: process })
      }
      if (item.kind === 'reasoning') reasoning = { items: process, index: process.length }
      process.push(item)
    } else {
      process = undefined
      sections.push({ kind: 'standalone', item })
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
