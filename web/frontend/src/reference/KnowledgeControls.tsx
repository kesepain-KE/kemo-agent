import { spring } from '../components/SpringMenu'
import { useCallback, useLayoutEffect, useRef, useState, type PointerEvent, type KeyboardEvent } from 'react'
import { createPortal } from 'react-dom'
import * as api from '../api/client'
import { ReferenceIcon as Icon } from '../components/KemoIcon'
import { t as tr } from '../i18n'
import type { KnowledgeEntryRef } from '../store/knowledgeClipboard'
import { mutate } from './shared.js'
import { joinPath } from './knowledgeDialogs.js'

const minimum = [180, 220, 360]
export function Separator({ index }: { index: number }) {
  const ref = useRef<HTMLDivElement>(null)
  const drag = useRef<{ id: number; x: number; widths: number[] } | null>(null)
  const label = tr(index ? '调整文件列表宽度' : '调整知识目录宽度')
  const workspace = useCallback(() => ref.current!.parentElement!, [])
  const widths = useCallback(() => Array.from(workspace().children).filter((_, i) => i % 2 === 0).map(el => el.getBoundingClientRect().width), [workspace])
  const update = useCallback((values: number[]) => {
    workspace().querySelectorAll('.knowledge-pane-resizer').forEach((el, i) => {
      if (!values[i] || !values[i + 1]) return
      el.setAttribute('aria-valuemax', String(Math.round(values[i] + values[i + 1] - minimum[i + 1])))
      el.setAttribute('aria-valuenow', String(Math.round(values[i])))
    })
  }, [workspace])
  useLayoutEffect(() => { update(widths()) }, [update, widths])
  function resize(values: number[], delta: number) {
    const offset = Math.max(minimum[index] - values[index], Math.min(delta, values[index + 1] - minimum[index + 1]))
    const next = [...values]
    next[index] += offset
    next[index + 1] -= offset
    next.forEach((width, i) => workspace().style.setProperty('--knowledge-pane-' + i, width + 'fr'))
    update(next)
  }
  function stop(e: PointerEvent) {
    if (drag.current?.id !== e.pointerId) return
    drag.current = null
    workspace().classList.remove('is-resizing')
  }
  return <div className="knowledge-pane-resizer" ref={ref} role="separator" aria-label={label} title={label} tabIndex={0} aria-orientation="vertical" aria-valuemin={minimum[index]}
    onFocus={() => update(widths())} onPointerDown={e => {
      if (e.button !== 0 || drag.current) return
      e.preventDefault(); e.currentTarget.focus({ preventScroll: true })
      drag.current = { id: e.pointerId, x: e.clientX, widths: widths() }
      e.currentTarget.setPointerCapture(e.pointerId); workspace().classList.add('is-resizing')
    }} onPointerMove={e => { const d = drag.current; if (d && d.id === e.pointerId) resize(d.widths, e.clientX - d.x) }}
    onPointerUp={stop} onPointerCancel={stop} onLostPointerCapture={stop} onKeyDown={e => {
      const delta: Record<string, number> = { ArrowLeft: -10, ArrowRight: 10, Home: -Infinity, End: Infinity }
      if (Object.hasOwn(delta, e.key)) { e.preventDefault(); resize(widths(), delta[e.key]) }
    }} />
}

export function FolderDraft({ user, directory, initial, close }: {
  user: string; directory: KnowledgeEntryRef; initial: string; close: (path?: string) => void
}) {
  const input = useRef<HTMLInputElement>(null)
  const [name, setName] = useState(initial)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  useLayoutEffect(() => { input.current?.focus(); input.current?.select() }, [])
  useLayoutEffect(() => { if (error && !busy) input.current?.focus() }, [busy, error])
  async function create() {
    if (busy) return
    const value = name.trim()
    if (!value || value === '.' || value === '..' || /[/\\]/.test(value)) {
      setError(tr('请输入文件夹名称，不要包含路径')); return
    }
    const path = joinPath(directory.relative_path, value)
    setBusy(true); setError('')
    try {
      await mutate(async () => {
        try { await api.createKnowledgeEntry(user, directory.scope, path, 'directory') }
        catch (cause) { setError(cause instanceof Error ? cause.message : tr('操作失败')); throw cause }
      }, tr('知识目录已更新'), () => close(path))
    } finally { setBusy(false) }
  }
  return <form className="knowledge-directory-entry is-selected knowledge-folder-draft" role="option" aria-label={tr('新建文件夹')} aria-selected="true" aria-busy={busy}
    onSubmit={e => { e.preventDefault(); void create() }}><div className="knowledge-entry-open"><span className="knowledge-entry-icon"><Icon name="folder" /></span>
      <div className="knowledge-entry-copy"><input className="input knowledge-folder-name" ref={input} value={name} aria-label={tr('文件夹名称')} autoComplete="off" disabled={busy}
        aria-invalid={!!error} aria-describedby={error ? 'knowledge-folder-error' : undefined} onChange={e => { setName(e.target.value); setError('') }}
        onKeyDown={e => {
          const composing = e.nativeEvent.isComposing || e.keyCode === 229
          if (e.key === 'Enter') { e.preventDefault(); if (!composing) void create() }
          if (!composing && e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close() }
        }} />{error && <small className="knowledge-folder-error" id="knowledge-folder-error" role="alert">{error}</small>}</div></div>
    <button className="icon-btn" type="submit" aria-label={tr('确认')} disabled={busy}><Icon name="check" small /></button>
    <button className="icon-btn" type="button" aria-label={tr('取消')} disabled={busy} onClick={() => close()}><Icon name="close" small /></button></form>
}

export function KnowledgeMenu({ x, y, actions, close, shortcut }: {
  x: number; y: number; actions: [string, string, () => void, boolean?][]; close: (restore?: boolean) => void; shortcut: (e: KeyboardEvent) => void
}) {
  const ref = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const menu = ref.current!
    menu.style.left = Math.max(8, Math.min(x, innerWidth - menu.offsetWidth - 8)) + 'px'
    menu.style.top = Math.max(8, Math.min(y, innerHeight - menu.offsetHeight - 8)) + 'px'
    menu.querySelector<HTMLButtonElement>('button:not(:disabled)')?.focus()
  }, [x, y])
  useLayoutEffect(() => {
    const menu = ref.current!
    const outside = (e: Event) => { if (!menu.contains(e.target as Node)) close() }
    document.addEventListener('pointerdown', outside, true)
    return () => document.removeEventListener('pointerdown', outside, true)
  }, [close])
  return createPortal(<div className={`menu knowledge-context-menu ${spring.pop}`} ref={ref} role="menu" aria-label={tr('知识条目操作')} onKeyDown={e => {
    shortcut(e)
    if (e.key === 'Escape') { e.stopPropagation(); close(true) }
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault()
      const items = Array.from(e.currentTarget.querySelectorAll<HTMLButtonElement>('button:not(:disabled)'))
      const i = items.findIndex(el => el === document.activeElement)
      items[(i + (e.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length]?.focus()
    }
  }}>{actions.map(([label, symbol, fn, disabled]) => <button key={label} className="menu-item" role="menuitem" disabled={disabled} onClick={() => { close(); fn() }}>
    <Icon name={symbol} small />{tr(label)}</button>)}</div>, document.body)
}
