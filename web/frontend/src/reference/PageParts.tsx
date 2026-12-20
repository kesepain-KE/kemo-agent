import { useRef, useState, type ReactNode } from 'react'
import { ReferenceIcon } from '../components/KemoIcon'
import { DocumentMarkdown } from '../components/DocumentMarkdown'
import { t as tr } from '../i18n'
import { navigate, copyText, statusTone, statusText } from './shared.js'

export function Doc({ content, readOnly }: { content: string; readOnly?: boolean }) {
  return <DocumentMarkdown content={content} onWidgetAction={readOnly ? undefined : action => {
    if (action.type === 'copy') void copyText(action.text)
    else navigate('/chat', { prompt: action.text })
  }} />
}

export function PageHead({ title, desc, children }: { title: string; desc?: string; children: ReactNode }) {
  return <div className="page-head"><div style={{ minWidth: 0 }}><h1 className="page-title">{title}</h1>
    {desc && <div className="page-desc">{tr(desc)}</div>}</div><div className="page-head-actions">{children}</div></div>
}

export function Empty({ title, desc, icon, action }: { action?: ReactNode; title: string; desc?: string; icon?: string }) {
  return <div className="empty">{icon && <div className="empty-icon"><ReferenceIcon name={icon} /></div>}
    <div className="empty-title">{title}</div>{desc && <div className="empty-desc">{tr(desc)}</div>}{action}</div>
}

export function Status({ value, label }: { value: string; label?: string }) {
  const tone = statusTone(value)
  return <span className={'badge badge-' + tone}><span className={'dot dot-' + tone} style={{ width: 5, height: 5, background: 'currentColor' }} />{label || statusText(value)}</span>
}

export function Meta({ rows }: { rows: [string, ReactNode][] }) {
  return <div className="desc-list" style={{ marginBottom: 'var(--s-4)' }}>{rows.map(([key, value]) =>
    <div className="desc-row" key={key}><span className="desc-key">{tr(key)}</span><div className="desc-val">{value}</div></div>)}</div>
}

export function SearchBox({ placeholder, value, update }: { placeholder: string; value: string; update: (q: string) => void }) {
  const input = useRef<HTMLInputElement>(null)
  return <div className="search-box"><ReferenceIcon name="search" small />
    <input className="input" ref={input} type="search" placeholder={placeholder} aria-label={placeholder} value={value} onChange={e => update(e.target.value)} />
    <button className="search-clear" hidden={!value} aria-label={tr('清除搜索')} onClick={() => { update(''); input.current?.focus() }}><ReferenceIcon name="close" small /></button></div>
}

export function usePage<T>(items: T[], current?: number, onPage?: (page: number) => void, size = 6) {
  const [local, setLocal] = useState(1)
  const index = current ?? local
  const go = onPage ?? setLocal
  const total = Math.max(1, Math.ceil(items.length / size))
  const page = Math.min(index, total)
  const start = Math.max(1, Math.min(page - 2, total - 4))
  const buttons = Array.from({ length: Math.min(total, 5) }, (_, i) => start + i)
  const button = (n: number) => <button key={n} aria-current={page === n ? 'page' : undefined} className={page === n ? 'is-active' : ''} onClick={() => go(n)}>{n}</button>
  const pager = total > 1 && <div className="pager">
    <button disabled={page === 1} onClick={() => go(page - 1)}>{tr('上一页')}</button>
    {start > 1 && button(1)}{start > 2 && '…'}{buttons.map(button)}{start + 5 < total && '…'}{start + 4 < total && button(total)}
    <button disabled={page === total} onClick={() => go(page + 1)}>{tr('下一页')}</button></div>
  return { visible: items.slice((page - 1) * size, page * size), pager, reset: () => go(1) }
}
