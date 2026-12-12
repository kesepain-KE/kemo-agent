import { t as tr, useLanguage } from '../../i18n'
import { createContext, type HTMLAttributes, type ReactNode, memo, useContext, useEffect, useId, useRef, useState } from 'react'
import { KemoIcon } from '../../reference/ReferenceIcon'
import ReactMarkdown, { type Components, type UrlTransform } from 'react-markdown'
import rehypeHighlight from 'rehype-highlight'
import remarkMath from '@ziloen/remark-math'
import remarkCjkFriendly from 'remark-cjk-friendly/parseOnly'
import type { Schema } from 'hast-util-sanitize'
import rehypeSanitize, { defaultSchema } from 'rehype-sanitize'
import remarkBreaks from 'remark-breaks'
import remarkEmoji from 'remark-emoji'
import remarkGfm from '../../markdownLinks'
import type { Element, Root } from 'hast'
import type { PluggableList, Plugin } from 'unified'
import { MathFormula } from './MathFormula'
import { MarkdownAlert, rehypeFootnoteLinks, remarkMarkdownExtras, type AlertKind } from './markdownExtras'
import { randomUUID } from '../../randomId'
import { copyFeedbackDuration } from '../../utils/copyFeedback'
import { StreamText, useLiveTextMotion, useStreamResize, useStreamTextStart } from './StreamText'
import { InlineWidgetBlock, InlineWidgetPending } from './InlineWidget'
import { splitInlineWidgets, type InlineWidgetAction, type InlineWidgetFence } from './inlineWidgetProtocol'
import styles from './MarkdownMessage.module.css'

let mermaidReady = false
let mermaidModule: Promise<typeof import('mermaid')> | null = null

async function getMermaid() {
  mermaidModule ||= import('mermaid')
  const instance = (await mermaidModule).default
  if (!mermaidReady) {
    instance.initialize({
      startOnLoad: false,
      theme: 'dark',
      securityLevel: 'sandbox',
    })
    mermaidReady = true
  }
  return instance
}

const markdownSchema: Schema = {
  ...defaultSchema,
  attributes: {
    ...defaultSchema.attributes,
    code: [
      ['className', /^language-./, 'math-inline', 'math-display'],
    ],
    blockquote: [
      ...(defaultSchema.attributes?.blockquote || []),
      ['className', /^markdown-alert-(?:note|tip|important|warning|caution)$/],
    ],
  },
}

const EXTERNAL_URL_RE = /^(https?:|mailto:|\/\/)/i

function sameOriginImageUrl(src: string): boolean {
  if (typeof window === 'undefined') return !EXTERNAL_URL_RE.test(src)
  try {
    const resolved = new URL(src, window.location.href)
    return ['http:', 'https:'].includes(resolved.protocol) && resolved.origin === window.location.origin
  } catch {
    return false
  }
}

export const safeUrlTransform: UrlTransform = (url) => {
  const value = url.trim()
  if (!value) return ''
  if (EXTERNAL_URL_RE.test(value)) return value
  const hasScheme = /^[a-z][a-z0-9+.-]*:/i.test(value)
  if (!hasScheme) return value
  return ''
}

function MermaidDiagram({ chart }: { chart: string }) {
  const renderId = useRef(`mermaid-${randomUUID()}`)
  const [svg, setSvg] = useState('')
  const [error, setError] = useState('')

  useEffect(() => {
    let active = true
    setSvg('')
    setError('')
    void getMermaid()
      .then((instance) => instance.render(renderId.current, chart))
      .then((result) => {
        if (active) setSvg(result.svg)
      })
      .catch((reason: unknown) => {
        if (!active) return
        setError(reason instanceof Error ? reason.message : String(reason))
      })
    return () => {
      active = false
    }
  }, [chart])

  if (error) {
    return <pre className={styles.mermaidError}>Mermaid 渲染失败：{error}</pre>
  }
  if (!svg) {
    return <div className={styles.mermaidLoading}>正在渲染图表…</div>
  }
  return <div className={styles.mermaid} dangerouslySetInnerHTML={{ __html: svg }} />
}

type MarkdownTreeNode = {
  type?: string
  value?: unknown
  children?: MarkdownTreeNode[]
}

function codeNodeText(node: unknown): string {
  if (!node || typeof node !== 'object') return ''
  const current = node as MarkdownTreeNode
  if (current.type === 'text') return typeof current.value === 'string' ? current.value : ''
  return Array.isArray(current.children) ? current.children.map(codeNodeText).join('') : ''
}

function legacyCopyText(text: string): boolean {
  if (typeof document.execCommand !== 'function') return false
  const textarea = document.createElement('textarea')
  const activeElement = document.activeElement instanceof HTMLElement ? document.activeElement : null
  textarea.value = text
  textarea.readOnly = true
  textarea.setAttribute('aria-hidden', 'true')
  textarea.style.position = 'fixed'
  textarea.style.inset = '0 auto auto 0'
  textarea.style.width = '1px'
  textarea.style.height = '1px'
  textarea.style.padding = '0'
  textarea.style.border = '0'
  textarea.style.opacity = '0'
  textarea.style.pointerEvents = 'none'
  document.body.appendChild(textarea)
  try {
    textarea.focus({ preventScroll: true })
    textarea.select()
    textarea.setSelectionRange(0, textarea.value.length)
    return document.execCommand('copy')
  } catch {
    return false
  } finally {
    textarea.remove()
    activeElement?.focus({ preventScroll: true })
  }
}

async function copyCodeText(text: string): Promise<void> {
  if (window.isSecureContext && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text)
      return
    } catch {
      // A secure-context clipboard call may still be denied by browser policy.
      // Fall through to the user-gesture-compatible legacy path.
    }
  }
  if (!legacyCopyText(text)) throw new Error('clipboard_unavailable')
}

type CopyState = 'idle' | 'copied' | 'error'

function CodeBlock({ code, children, preProps }: {
  code: string
  children: ReactNode
  preProps: HTMLAttributes<HTMLPreElement>
}) {
  useLanguage()
  const [copyState, setCopyState] = useState<CopyState>('idle')
  const resetTimer = useRef<number | null>(null)

  useEffect(() => {
    setCopyState('idle')
    return () => {
      if (resetTimer.current !== null) window.clearTimeout(resetTimer.current)
    }
  }, [code])

  const copy = () => {
    if (!code) return
    if (resetTimer.current !== null) window.clearTimeout(resetTimer.current)
    void copyCodeText(code)
      .then(() => setCopyState('copied'))
      .catch(() => setCopyState('error'))
      .finally(() => {
        resetTimer.current = window.setTimeout(() => setCopyState('idle'), copyFeedbackDuration())
      })
  }

  const label = copyState === 'copied' ? tr('已复制') : copyState === 'error' ? tr('复制失败') : tr('复制')
  const icon = copyState === 'copied' ? 'check' : copyState === 'error' ? 'alert' : 'copy'

  return (
    <div className={styles.codeBlockWrapper}>
      <button
        type="button"
        className={`${styles.copyButton} ${copyState !== 'idle' ? styles[copyState] : ''}${copyState === 'copied' ? ' copy-feedback' : ''}`}
        onClick={copy}
        disabled={!code}
        aria-label={label}
        title={label}
      >
        <KemoIcon name={icon} size={14} />
        <span aria-live="polite">{label}</span>
      </button>
      <pre {...preProps}>{children}</pre>
    </div>
  )
}

const streamOffset = createContext<number | undefined>(undefined)
const markdownContext = createContext<{
  source: string
  streaming: boolean
  onWidgetAction?: (action: InlineWidgetAction) => void
}>({ source: '', streaming: false })

function isClosedFence(node: Element, source: string): boolean {
  const start = node.position?.start.offset
  const end = node.position?.end.offset
  if (start === undefined || end === undefined) return false
  const block = source.slice(start, end)
  const open = /^(`{3,}|~{3,})/.exec(block)?.[1]
  const close = /\n(?:[ \t]*>[ \t]?)*[ \t]*(`{3,}|~{3,})[ \t\r]*$/.exec(block)?.[1]
  return Boolean(open && close && open[0] === close[0] && close.length >= open.length)
}

declare module 'hast' {
  interface ElementData {
    streamText?: { text: string; offset: number }
    inlineWidget?: InlineWidgetFence
  }
}

const rehypeInlineWidgets: Plugin<[], Root> = () => (tree, file) => {
  const fences = new Map(splitInlineWidgets(String(file.value))
    .filter((segment) => segment.type === 'widget').map((segment) => [segment.offset, segment]))
  const children: Root['children'] = []
  let prose: Element['children'] = []
  const flushProse = () => {
    if (prose.some((node) => node.type !== 'text' || node.value.trim())) children.push({
      type: 'element', tagName: 'div', properties: { className: ['markdown-text'] }, children: prose,
    })
    prose = []
  }
  for (const node of tree.children) {
    if (node.type === 'element' && node.tagName === 'pre') {
      const offset = node.position?.start.offset
      const fence = offset === undefined ? undefined : fences.get(offset)
      if (fence) {
        flushProse()
        node.data = { ...node.data, inlineWidget: fence }
        children.push(node)
        continue
      }
    }
    if (node.type !== 'doctype') prose.push(node)
  }
  flushProse()
  tree.children = children
}

const specialText = new Set(['a', 'code', 'pre', 'table', 'math', 'svg'])
const rehypeStreamText: Plugin<[], Root> = () => (tree, file) => {
  const source = String(file.value)
  function visit(parent: Root | Element) {
    if (parent.type === 'element' && specialText.has(parent.tagName)) return
    for (const [index, node] of parent.children.entries()) {
      if (node.type === 'element') visit(node)
      if (node.type !== 'text' || !node.value.trim()) continue
      const offset = node.position?.start.offset
      const end = node.position?.end.offset
      if (offset === undefined || end === undefined || source.slice(offset, end) !== node.value) continue
      parent.children[index] = {
        type: 'element', tagName: 'span', properties: {}, children: [],
        data: { streamText: { text: node.value, offset } },
      }
    }
  }
  visit(tree)
}

const markdownComponents: Components = {
  span: function MarkdownSpan({ node, children, ...props }) {
    const from = useContext(streamOffset)
    const part = node?.data?.streamText
    if (!part) return <span {...props}>{children}</span>
    return <StreamText key={part.offset} text={part.text}
      from={from === undefined ? undefined : Math.min(part.text.length, Math.max(0, from - part.offset))} />
  },
  a({ node: _node, href, children, ...props }) {
    if (!href) return <span>{children}</span>
    const external = EXTERNAL_URL_RE.test(href)
    return (
      <a
        {...props}
        href={href}
        target={external ? '_blank' : undefined}
        rel={external ? 'noopener noreferrer' : undefined}
      >
        {children}
      </a>
    )
  },
  table({ node: _node, children, ...props }) {
    return (
      <div className={styles.tableWrap} role="region" aria-label={tr('表格')} tabIndex={0}>
        <table {...props}>{children}</table>
      </div>
    )
  },
  blockquote({ node: _node, className, children, ...props }) {
    const kind = className?.match(/^markdown-alert-(note|tip|important|warning|caution)$/)?.[1]
    return kind ? <MarkdownAlert kind={kind as AlertKind}>{children}</MarkdownAlert> : <blockquote {...props}>{children}</blockquote>
  },
  code({ node, className, children, ...props }) {
    return className?.split(' ').includes('math-inline')
      ? <MathFormula source={codeNodeText(node)} />
      : <code {...props} className={className}>{children}</code>
  },
  pre: function MarkdownPre({ node, children, ...props }) {
    const { source, streaming, onWidgetAction } = useContext(markdownContext)
    const widget = node?.data?.inlineWidget
    if (widget) {
      return widget.complete
        ? <InlineWidgetBlock key={widget.key} source={widget.source} blocked={widget.blocked} onAction={onWidgetAction} />
        : <InlineWidgetPending interrupted={!streaming} />
    }
    const child = node?.children?.[0]
    if (child?.type === 'element' && child.tagName === 'code') {
      const classes = Array.isArray(child.properties?.className)
        ? child.properties.className.map(String)
        : []
      const code = codeNodeText(child).replace(/\n$/, '')
      if (classes.includes('math-display')) return <MathFormula source={code} display />
      if (node && classes.includes('language-math') && isClosedFence(node, source)) return <MathFormula source={code} display />
      if (node && classes.includes('language-mermaid') && isClosedFence(node, source)) return <MermaidDiagram chart={code} />
      return <CodeBlock code={code} preProps={props}>{children}</CodeBlock>
    }
    return <pre {...props}>{children}</pre>
  },
  img({ node: _node, src, alt, ...props }) {
    if (!src) return null
    if (!sameOriginImageUrl(src)) {
      return (
        <a href={src} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">
          {alt ? `外部图片：${alt}` : '查看外部图片'}
        </a>
      )
    }
    return <img {...props} src={src} alt={alt || ''} loading="lazy" referrerPolicy="no-referrer" />
  },
  input({ node: _node, type, checked, ...props }) {
    if (type === 'checkbox') {
      return <input {...props} type="checkbox" checked={Boolean(checked)} disabled readOnly />
    }
    return <input {...props} type={type} />
  },
}

export interface MarkdownMessageProps {
  content: string
  streaming?: boolean
  reveal?: boolean
  className?: string
  onRevealLayout?: () => void
  onWidgetAction?: (action: InlineWidgetAction) => void
  inlineWidgets?: boolean
}

const streamingRemarkPlugins: PluggableList = [
  [remarkGfm, { singleTilde: false }], remarkCjkFriendly, [remarkMath, { displayMathInText: true }], remarkMarkdownExtras,
]
const staticRemarkPlugins: PluggableList = [...streamingRemarkPlugins, remarkBreaks, remarkEmoji]
const MarkdownText = memo(function MarkdownText({ source, streaming, inlineWidgets, onWidgetAction }: {
  source: string
  streaming: boolean
  inlineWidgets: boolean
  onWidgetAction?: (action: InlineWidgetAction) => void
}) {
  useLanguage()
  const prefix = 'kemo-md-' + useId().replace(/[^a-zA-Z0-9_-]/g, '') + '-'
  const rehypePlugins: PluggableList = [
    [rehypeSanitize, markdownSchema],
    [rehypeFootnoteLinks, prefix + 'label', markdownSchema.clobberPrefix || ''],
    ...(inlineWidgets ? [rehypeInlineWidgets] : []),
    streaming ? rehypeStreamText : [rehypeHighlight, { plainText: ['math', 'mermaid', 'kemo-widget'] }],
  ]
  return (
    <markdownContext.Provider value={{ source, streaming, onWidgetAction }}>
      <ReactMarkdown
        remarkPlugins={streaming ? streamingRemarkPlugins : staticRemarkPlugins}
        remarkRehypeOptions={{ clobberPrefix: prefix, footnoteLabel: tr('脚注'), footnoteBackLabel: tr('返回正文') }}
        rehypePlugins={rehypePlugins}
        components={markdownComponents}
        urlTransform={safeUrlTransform}
      >{source}</ReactMarkdown>
    </markdownContext.Provider>
  )
})

// The parent keys this mounted memo boundary by message id. Its parsed tree and
// local widget state survive deltas appended to other messages in the same run.
export const MarkdownMessage = memo(function MarkdownMessage({
  content, streaming = false, reveal = streaming, className = '', onRevealLayout, onWidgetAction, inlineWidgets = true,
}: MarkdownMessageProps) {
  const ref = useRef<HTMLDivElement>(null)
  const enabled = useLiveTextMotion(ref, streaming && reveal)
  const from = useStreamTextStart(content, enabled)
  const classes = [styles.markdownBody, 'markdown-body', streaming ? styles.streaming : '', className]
    .filter(Boolean)
    .join(' ')
  useStreamResize(ref, streaming ? onRevealLayout : undefined)

  return (
    <div className={classes} ref={ref}>
      <streamOffset.Provider value={from}>
        <MarkdownText source={content} streaming={streaming} inlineWidgets={inlineWidgets} onWidgetAction={onWidgetAction} />
      </streamOffset.Provider>
    </div>
  )
})
