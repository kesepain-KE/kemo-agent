import type { OverviewResponse } from '../types/api'

type ContextTokens = OverviewResponse['context_snapshot'] | OverviewResponse['context_window']['tokens']

export function isTokenCount(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
}

const positive = (value?: number) => isTokenCount(value) && value > 0 ? value : undefined

export function contextUsage(tokens?: ContextTokens, fallback?: number) {
  // 未声明总窗口时，快照中的 context_window_tokens 和 percent 可能来自全局配置。
  const modelWindow = tokens?.context_window_source === 'model' ? positive(tokens.context_window_tokens) : undefined
  const inputLimit = positive(tokens?.input_limit_tokens)
  const declaredInput = tokens?.input_limit_source === 'max_input_tokens' ? inputLimit : undefined
  const capacity = modelWindow ?? declaredInput ?? positive(tokens?.capacity_tokens) ?? positive(fallback)
  const capacityLabel = modelWindow ? '模型声明窗口' : declaredInput ? '输入预算 · 总窗口未声明' : '配置兜底'
  const available = tokens && ('available' in tokens ? tokens.available === true : tokens.source !== 'unavailable')
  const total = available && isTokenCount(tokens.total_tokens) ? tokens.total_tokens : undefined
  const fraction = total !== undefined && capacity !== undefined ? total / capacity : undefined
  return { capacity, capacityLabel, inputLimit, total, fraction }
}

const compactTokens = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 })
export const formatContextTokens = (value: number | undefined, estimate = false) => isTokenCount(value)
  ? `${estimate ? '~' : ''}${compactTokens.format(value)}` : '—'

export const formatContextPercent = (fraction: number | undefined, language: string) =>
  fraction !== undefined && Number.isFinite(fraction)
    ? new Intl.NumberFormat(language, { style: 'percent', maximumFractionDigits: 1 }).format(fraction) : '—'
