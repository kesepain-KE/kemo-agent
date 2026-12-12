import { CircleAlert, CircleHelp, Info, Lightbulb, TriangleAlert } from 'lucide-react'
import type { Blockquote, Nodes, Root } from 'mdast'
import type { Element, Root as HastRoot } from 'hast'
import type { ReactNode } from 'react'
import type { Plugin } from 'unified'
import { t } from '../../i18n'
import styles from './MarkdownMessage.module.css'

const alerts = {
  note: { label: '注记', Icon: Info },
  tip: { label: '提示', Icon: Lightbulb },
  important: { label: '重要', Icon: CircleHelp },
  warning: { label: '警告', Icon: TriangleAlert },
  caution: { label: '谨慎', Icon: CircleAlert },
} as const

export type AlertKind = keyof typeof alerts
const alertMarker = /^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*(?:\r?\n|$)/

function convertAlert(node: Blockquote, source: string) {
  const first = node.children[0]
  const marker = first?.type === 'paragraph' ? first.children[0] : undefined
  if (first?.type !== 'paragraph' || marker?.type !== 'text') return
  const match = alertMarker.exec(marker.value)
  const start = marker.position?.start.offset
  if (!match || start === undefined || !source.startsWith(match[0].trimEnd(), start)) return

  if (!match[0].includes('\n')) {
    const next = first.children[1]
    const end = marker.position?.end.offset ?? start
    if (next && next.type !== 'break' && !/^(?:\r?\n|$)/.test(source.slice(end))) return
    first.children.splice(0, next?.type === 'break' ? 2 : 1)
  } else {
    marker.value = marker.value.slice(match[0].length)
    marker.position = undefined
  }
  if (!first.children.length) node.children.shift()

  node.data = { ...node.data, hProperties: { className: ['markdown-alert-' + match[1].toLowerCase()] } }
}

export const remarkMarkdownExtras: Plugin<[], Root> = () => (tree, file) => {
  const source = String(file.value)
  function visit(node: Nodes) {
    if (node.type === 'blockquote') convertAlert(node, source)
    if ('children' in node) node.children.forEach(visit)
  }
  visit(tree)
}

export const rehypeFootnoteLinks: Plugin<[string, string], HastRoot> = (label, clobberPrefix) => (tree) => {
  // Point each generated link at its sanitized ID, including the shared GFM heading.
  const headingId = clobberPrefix + label
  function visit(node: HastRoot | Element) {
    if (node.type === 'element') {
      const { properties } = node
      if (node.tagName === 'h2' && properties.id === clobberPrefix + 'footnote-label') properties.id = headingId
      const isReference = 'dataFootnoteRef' in properties
      if (node.tagName === 'a' && (isReference || 'dataFootnoteBackref' in properties)) {
        if (typeof properties.href === 'string' && properties.href.startsWith('#')) {
          properties.href = '#' + clobberPrefix + properties.href.slice(1)
        }
        if (isReference) properties.ariaDescribedBy = [headingId]
      }
    }
    for (const child of node.children) if (child.type === 'element') visit(child)
  }
  visit(tree)
}

export function MarkdownAlert({ kind, children }: { kind: AlertKind; children: ReactNode }) {
  const { label, Icon } = alerts[kind]
  return (
    <aside className={styles.alert} data-kind={kind} role="note" aria-label={t(label)}>
      <div className={styles.alertLabel}><Icon size={16} aria-hidden="true" />{t(label)}</div>
      {children}
    </aside>
  )
}
