import { t as tr, useLanguage } from '../i18n'
import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { copyFeedbackDuration } from '../utils/copyFeedback'
import { AlertCircle, ArrowDownRight, CheckCircle2, Clock, Square, Wrench } from 'lucide-react'
import { KemoIcon } from './KemoIcon'
import { CopyLabel } from './CopyLabel'
import { useQuery } from '@tanstack/react-query'
import { getHistory } from '../api/client'
import { chooseGuidanceHandoff } from '../api/streamClient'
import { ApiError } from '../api/transport'
import type { ChatItem, GuidanceHandoffAction } from '../types/api'
import { copyText } from '../utils/clipboard'
import { ShellJobLink } from './workspace/ShellJobLink'
import { NativeMediaLinks } from './NativeMediaLinks'
import { StreamText, useLiveTextMotion, useStreamResize, useStreamTextStart } from './Chat/StreamText'

const SENSITIVE_ARGUMENT_KEY = /(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password|passwd|authorization|cookie|credential|private[_-]?key)/i

function redactToolArgument(value: unknown, key = ''): unknown {
  if (key && SENSITIVE_ARGUMENT_KEY.test(key)) return '••••'
  if (Array.isArray(value)) return value.map((item) => redactToolArgument(item))
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value as Record<string, unknown>).map(([childKey, childValue]) => [childKey, redactToolArgument(childValue, childKey)]))
  }
  return value
}

function compactArgumentValue(value: unknown) {
  if (typeof value === 'string') return value.replace(/\s+/g, ' ').trim() || '空字符串'
  if (value === null) return 'null'
  if (value === undefined) return '—'
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  try {
    return JSON.stringify(value).replace(/\s+/g, ' ')
  } catch {
    return String(value)
  }
}

export function toolArgumentSummary(persistedText: string | undefined, value: unknown) {
  let source = value
  const valueIsEmptyObject = source && typeof source === 'object' && !Array.isArray(source) && Object.keys(source as Record<string, unknown>).length === 0
  if ((source === undefined || valueIsEmptyObject) && persistedText?.trim()) {
    try {
      source = JSON.parse(persistedText)
    } catch {
      const summary = persistedText
        .replace(/\s+/g, ' ')
        .replace(/((?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password|passwd|authorization|cookie|credential|private[_-]?key)\s*[:=]\s*)([^\s,;}]+)/gi, '$1••••')
        .trim()
      return summary || tr('无参数')
    }
  }
  const redacted = redactToolArgument(source ?? {})
  if (redacted && typeof redacted === 'object' && !Array.isArray(redacted)) {
    const entries = Object.entries(redacted as Record<string, unknown>)
    if (!entries.length) return tr('无参数')
    return entries.map(([key, entry]) => `${key}: ${compactArgumentValue(entry)}`).join(' · ')
  }
  return compactArgumentValue(redacted)
}

function toolPayloadPreview(
  persistedText: string | undefined,
  value: unknown,
  sourceTruncated = false,
) {
  const source = persistedText === undefined ? value : persistedText
  let rendered = formatToolPayload(source)
  rendered ||= ''
  return sourceTruncated
    ? `${rendered}\n\n… 源数据已达到上游限制，以上为当前可用内容`
    : rendered
}

function formatToolPayload(value: unknown): string {
  if (typeof value === 'string') {
    const trimmed = value.trim()
    const parsed = parseNestedToolJson(trimmed)
    if (parsed !== undefined) return formatToolValue(parsed)
    return value
  }
  return formatToolValue(value)
}

function parseNestedToolJson(value: string): unknown | undefined {
  if (!value || !/^[\[{]/.test(value)) return undefined
  try {
    return JSON.parse(value)
  } catch {
    return undefined
  }
}

function formatToolValue(value: unknown, depth = 0): string {
  if (value === null) return 'null'
  if (value === undefined) return 'undefined'
  if (typeof value === 'string') {
    const nested = parseNestedToolJson(value.trim())
    if (nested !== undefined) return formatToolValue(nested, depth)
    if (value.includes('\n')) {
      const continuationIndent = '  '.repeat(depth)
      return `"${escapeToolString(value, true).replace(/\n/g, `\n${continuationIndent}`)}"`
    }
    return JSON.stringify(value)
  }
  if (typeof value !== 'object') return JSON.stringify(value)

  const indent = '  '.repeat(depth)
  const childIndent = '  '.repeat(depth + 1)
  if (Array.isArray(value)) {
    if (!value.length) return '[]'
    return `[\n${value.map((item) => `${childIndent}${formatToolValue(item, depth + 1)}`).join(',\n')}\n${indent}]`
  }

  const entries = Object.entries(value as Record<string, unknown>)
  if (!entries.length) return '{}'
  return `{\n${entries.map(([key, item]) => {
    const formatted = formatToolValue(item, depth + 1)
    return `${childIndent}${JSON.stringify(key)}: ${formatted}`
  }).join(',\n')}\n${indent}}`
}

function escapeToolString(value: string, multiline = false) {
  return value
    .replace(/\\/g, '\\\\')
    .replace(/"/g, '\\"')
    .replace(/\r\n?/g, '\n')
    .replace(/\n/g, multiline ? '\n' : '\\n')
    .replace(/\t/g, multiline ? '\t' : '\\t')
}

export const ReasoningTrace = memo(function ReasoningTrace({ item, reveal = false, toolBoundary, onRevealLayout }: {
  item: Extract<ChatItem, { kind: 'reasoning' }>; reveal?: boolean; toolBoundary?: string; onRevealLayout?: () => void
}) {
  useLanguage()
  const streaming = Boolean(item.streaming)
  const [disclosure, setDisclosure] = useState({ streaming, open: streaming })
  const open = disclosure.streaming === streaming ? disclosure.open : streaming
  if (disclosure.streaming !== streaming) setDisclosure({ streaming, open })
  const [copied, setCopied] = useState(false)
  const copyTimer = useRef<number | undefined>(undefined)
  const bodyRef = useRef<HTMLDivElement | null>(null)
  const textRef = useRef<HTMLPreElement | null>(null)
  const followBodyRef = useRef(true)
  const [following, setFollowing] = useState(true)
  const followBodyFrom = (value: boolean) => {
    if (followBodyRef.current === value) return
    followBodyRef.current = value
    setFollowing(value)
  }
  const enabled = useLiveTextMotion(textRef, reveal && streaming && open && following)
  const from = useStreamTextStart(item.content, enabled, toolBoundary)

  const followBody = useCallback(() => {
    const body = bodyRef.current
    if (body && followBodyRef.current) body.scrollTop = body.scrollHeight
  }, [])
  const followLayout = useCallback(() => {
    followBody()
    onRevealLayout?.()
  }, [followBody, onRevealLayout])
  useStreamResize(textRef, streaming && open ? followLayout : undefined)

  useEffect(() => () => window.clearTimeout(copyTimer.current), [])

  useEffect(() => {
    if (!open || !streaming) return
    const frame = window.requestAnimationFrame(followBody)
    return () => window.cancelAnimationFrame(frame)
  }, [item.content, open, streaming, followBody])

  const copy = async () => {
    await copyText(item.content)
    setCopied(true)
    window.clearTimeout(copyTimer.current)
    copyTimer.current = window.setTimeout(() => setCopied(false), copyFeedbackDuration())
  }
  const toggle = () => {
    if (!open) followBodyFrom(true)
    setDisclosure({ streaming, open: !open })
  }
  return (
    <article data-output-id={item.id} className={`trace ${streaming ? 'streaming' : 'complete'} ${open ? 'open' : ''}`}>
      <button className="trace-head" onClick={toggle} aria-expanded={open}>
        <span className="trace-phase">
          <KemoIcon name="skills" size={15} />{streaming ? tr('正在思考') : tr('思考过程')}
          {streaming && <span className="typing-dots" aria-hidden="true"><i /><i /><i /></span>}
        </span><KemoIcon name="chevronDown" size={15} />
      </button>
      <div className="trace-collapse" inert={!open} aria-hidden={!open}><div>
      <div
        className="trace-body"
        ref={bodyRef}
        onScroll={(event) => {
          const element = event.currentTarget
          followBodyFrom(element.scrollHeight - element.scrollTop - element.clientHeight <= 32)
        }}
      >
        <pre ref={textRef}>
          {item.content ? <StreamText text={item.content} from={from} /> : tr('等待内容…')}
        </pre>
        <div className="trace-body-actions">
          <button className={`event-copy-btn ${copied ? 'copy-feedback' : ''}`} onClick={() => void copy()} disabled={!item.content} aria-label={tr('复制思考过程')}><CopyLabel copied={copied} /></button>
        </div>
      </div>
      </div></div>
    </article>
  )
})

export const ToolCallCard = memo(function ToolCallCard({ item, user = '', sessionId = '' }: { item: Extract<ChatItem, { kind: 'tool' }>; user?: string; sessionId?: string }) {
  useLanguage()
  const [open, setOpen] = useState(false)
  const [mounted, setMounted] = useState(false)
  const [liveElapsedMs, setLiveElapsedMs] = useState(0)
  const elapsedStartedAt = useRef(Date.now())

  useEffect(() => {
    if (item.status !== 'running') return
    elapsedStartedAt.current = Date.now()
    setLiveElapsedMs(0)
    const timer = window.setInterval(() => {
      setLiveElapsedMs(Date.now() - elapsedStartedAt.current)
    }, 250)
    return () => window.clearInterval(timer)
  }, [item.status])

  const statusLabel = item.status === 'running' ? tr('运行中')
    : item.status === 'handed_off' ? tr('已转后台')
      : item.status === 'still_running' ? '超时后未确认退出'
      : item.status === 'cancelling' ? tr('正在停止')
      : item.status === 'cancelled' ? '已中断'
      : item.status === 'stop_exit_unconfirmed' ? '未确认退出'
      : item.status === 'success' ? tr('已完成') : tr('失败')
  const argumentSummary = toolArgumentSummary(item.argumentsText, item.arguments)
  const elapsed = item.status === 'running'
    ? `${(liveElapsedMs / 1000).toFixed(1)} s`
    : elapsedLabel(item.elapsedMs ?? liveElapsedMs)
  return (
    <article data-output-id={item.id} className={`tool-call ${open ? 'open' : ''}`}>
      <button className="tool-call-head" onClick={() => { setMounted(true); setOpen((value) => !value) }} aria-expanded={open}>
        <span className="tool-call-icon"><Wrench size={15} /></span>
        <span className="tool-call-copy"><strong>{item.name || tr('未知工具')}</strong></span>
        <span className="tool-call-summary" title={argumentSummary}>{argumentSummary}</span>
        <span className="tool-call-meta">
          <span className="tool-elapsed">{elapsed}</span>
          <KemoIcon name="chevronDown" className="tool-call-chevron" size={15} />
          <span className={`tool-call-status ${item.status}`} aria-label={statusLabel} title={statusLabel}>
            {item.status === 'running' && <KemoIcon name="spinner" className="tool-running-spinner" />}
            {item.status === 'success' && <CheckCircle2 size={17} />}
            {item.status === 'handed_off' && statusLabel}
            {item.status === 'error' && <><AlertCircle size={17} />{statusLabel}</>}
            {item.status === 'still_running' && <AlertCircle size={17} />}
            {item.status === 'cancelling' && <KemoIcon name="spinner" className="tool-running-spinner" />}
            {item.status === 'cancelled' && <KemoIcon name="stop" size={14} />}
            {item.status === 'stop_exit_unconfirmed' && <AlertCircle size={17} />}
          </span>
        </span>
      </button>
      <ShellJobLink user={user} sessionId={sessionId} name={item.name} result={item.result} resultText={item.resultText} handedOff={item.status === 'handed_off'} />
      <NativeMediaLinks user={user} sessionId={sessionId} item={item} />
      <div className="tool-call-collapse" inert={!open} aria-hidden={!open}><div>
      {item.historyDetail
        ? open && <ToolHistoryBody user={user} sessionId={sessionId} item={item} reference={item.historyDetail} />
        : mounted && <ToolBody item={item} />}
      </div></div>
    </article>
  )
})

type ToolItem = Extract<ChatItem, { kind: 'tool' }>

function ToolHistoryBody({ user, sessionId, item, reference }: {
  user: string; sessionId: string; item: ToolItem; reference: NonNullable<ToolItem['historyDetail']>
}) {
  const { integrationId, seq } = reference
  const detail = useQuery({
    queryKey: ['history-tool', user, sessionId, integrationId, seq, item.executionId],
    queryFn: async ({ signal }) => {
      const page = await getHistory(user, sessionId, { view: 'tool', integrationId, toolSeq: seq }, signal)
      const card = page.cards.find(row => row.integration_id === integrationId && row.seq === seq)
      if (!card?.tool || card.tool.execution_id !== item.executionId) throw new Error(tr('读取失败'))
      return card.tool
    },
    gcTime: 0, staleTime: Infinity, retry: false,
  })
  if (detail.isPending) return <div className="tool-call-body" role="status">{tr('正在加载…')}</div>
  if (detail.isError) return <div className="tool-call-body" role="alert">{tr('读取失败')} · <button
    type="button" onClick={() => void detail.refetch()}>{tr('重试')}</button></div>
  return <ToolBody item={{ ...item, argumentsText: detail.data.arguments_text,
    argumentsTruncated: detail.data.arguments_truncated, resultText: detail.data.result_text,
    resultTruncated: detail.data.result_truncated }} />
}

function ToolBody({ item }: { item: ToolItem }) {
  const body = useMemo(() => ({
    arguments: toolPayloadPreview(item.argumentsText, item.arguments ?? {}, item.argumentsTruncated),
    result: item.status === 'running'
      ? null
      : item.result === undefined && item.resultText === undefined
        ? '工具未返回结果'
      : toolPayloadPreview(item.resultText, item.result, item.resultTruncated),
  }), [item.argumentsText, item.arguments, item.argumentsTruncated,
    item.status, item.result, item.resultText, item.resultTruncated])
  return <div className="tool-call-body">
    {item.status === 'still_running' && <p role="status">{tr('超时后未确认退出，执行结果尚未确认，请先核对状态，勿重复执行。')}</p>}
    <div className="tool-call-grid">
      <div className="tool-call-panel"><label>{tr('输入参数')}</label><pre>{body.arguments}</pre></div>
      <div className={`tool-call-panel ${body.result === null ? 'waiting' : ''}`}>
        <label>{['cancelled', 'cancelling', 'stop_exit_unconfirmed'].includes(item.status) ? tr('结果快照（不完整）') : tr("返回结果")}</label>
        {body.result === null
          ? <div className="tool-result-waiting"><KemoIcon name="spinner" className="tool-running-spinner" size={14} />{tr('工具仍在运行，完成后显示结果')}</div>
          : <pre>{body.result}</pre>}
      </div>
    </div>
  </div>
}

const handoffOptions = {
  background: { Icon: ArrowDownRight, label: '转后台并继续引导' },
  stop: { Icon: Square, label: '停止此调用并继续引导' },
  wait: { Icon: Clock, label: '继续等待' },
}

type HandoffNoticeProps = {
  item: Extract<ChatItem, { kind: 'guidance_handoff' }>; user: string; sessionId: string; actionable: boolean
}

export function GuidanceHandoffNotice({ item, user, sessionId, actionable }: HandoffNoticeProps) {
  useLanguage()
  const actions = item.actions
  if (actions?.length && (!actionable || !item.runId || !sessionId)) return null
  return <div className="guidance-handoff-notice">
    <span role="status">{tr(item.content)}</span>
    {actions?.length ? <GuidanceHandoffChoices key={actions.join(',')} item={item} user={user} sessionId={sessionId} /> : null}
  </div>
}

function GuidanceHandoffChoices({ item, user, sessionId }: Omit<HandoffNoticeProps, 'actionable'>) {
  const locked = useRef(false)
  const [disabled, setDisabled] = useState(false)
  const [error, setError] = useState('')
  const choose = async (action: GuidanceHandoffAction) => {
    if (locked.current || !item.runId) return
    locked.current = true
    setDisabled(true)
    setError('')
    try {
      await chooseGuidanceHandoff(user, sessionId, item.runId, item.guidanceId, item.executionId, action)
    } catch (err) {
      setError(err instanceof Error ? err.message : tr('未能提交选择'))
      if (!(err instanceof ApiError && [404, 409].includes(err.status))) {
        locked.current = false
        setDisabled(false)
      }
    }
  }
  return <>
    <div className="guidance-handoff-actions" role="group" aria-label={tr('工具调用处理方式')}>
      {item.actions?.map((action) => {
        const { Icon, label } = handoffOptions[action]
        return <button key={action} type="button" data-action={action} disabled={disabled} onClick={() => void choose(action)}>
          <Icon size={13} aria-hidden="true" />{tr(label)}
        </button>
      })}
    </div>
    {error && <div role="alert">{error}</div>}
  </>
}

function metric(value: unknown) {
  const number = Number(value)
  return Number.isFinite(number) ? number : 0
}

function elapsedLabel(value: number | undefined) {
  if (value === undefined) return '—'
  if (value >= 60_000) return `${(value / 60_000).toFixed(1)} min`
  if (value >= 1_000) return `${(value / 1_000).toFixed(1)} s`
  return `${value} ms`
}

export const UsageCard = memo(function UsageCard({ item }: { item: Extract<ChatItem, { kind: 'usage' }> }) {
  useLanguage()
  const prompt = metric(item.usage.prompt_tokens)
  const completion = metric(item.usage.completion_tokens)
  const cached = item.usage.cached_prompt_tokens == null ? undefined : metric(item.usage.cached_prompt_tokens)
  const hitRate = item.usage.cache_hit_rate == null ? undefined : metric(item.usage.cache_hit_rate)
  return <article className="usage-card" role="group" aria-label={item.planTotal ? tr('任务计划运行统计') : item.round ? tr('第 {round} 轮运行统计', { round: item.round }) : tr('本轮运行统计')}>
    <div className="usage-card-head">
      <span className="usage-summary-chip"><small>{tr('输入')}</small><strong>{prompt.toLocaleString()}</strong></span>
      <span className="usage-summary-chip"><small>{tr('输出')}</small><strong>{completion.toLocaleString()}</strong></span>
      <span className="usage-summary-chip"><small>{tr('缓存')}</small><strong>{cached === undefined ? '—' : cached.toLocaleString()}</strong></span>
      <span className="usage-summary-chip"><small>{tr('命中率')}</small><strong>{hitRate === undefined ? '—' : `${(hitRate * 100).toFixed(1)}%`}</strong></span>
      {item.providerRequestCount !== undefined ? <span className="usage-summary-chip" title={tr('本轮所有模型请求的累计计量')}><small>{tr('请求')}</small><strong>{item.providerRequestCount}</strong></span> : null}
      <span className="usage-summary-chip"><small>{tr("耗时")}</small><strong>{elapsedLabel(item.elapsedMs)}</strong></span>
    </div>
  </article>
})
