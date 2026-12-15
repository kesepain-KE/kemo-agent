import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ReferenceIcon as Icon } from '../components/KemoIcon'
import { t as tr } from '../i18n'
import * as api from '../api/client'
import type { MemorySummaryResponse, ImportantMemoryResponse } from '../types/api'
import { fmtBytes, fmtRelative, mutate, Overlay, refreshPage, toast } from './shared.js'
import { Doc, Empty, Meta, PageHead, Status, usePage } from './PageParts'
import { openNewMemory, reviewMemory } from './memoryDialogs.js'
import { mountMemorySources } from './memorySources.js'

const tiers = {
  seven_days: ['七日记忆', 'clock', '短期，易过期'], one_month: ['一月记忆', 'history', '中期'],
  half_year: ['半年记忆', 'archive', '长期'], permanent: ['永久记忆', 'star', '不过期，禁止降级'],
  important: ['临时重要记忆', 'zap', '独立文件，不可删除'],
}
type Tier = keyof typeof tiers
const weighted = (tier: string) => ['seven_days', 'one_month', 'half_year'].includes(tier)
function time(value?: string | null, local = false) {
  if (!value || Number.isNaN(Date.parse(value))) return '—'
  return new Intl.DateTimeFormat('sv-SE', { timeZone: local ? 'Asia/Shanghai' : 'UTC', year: 'numeric', month: '2-digit',
    day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(new Date(value)) + (local ? '（+08:00）' : '（UTC）')
}

function Sources({ user, id }: { user: string; id: string }) {
  const ref = useRef<HTMLElement>(null)
  useEffect(() => {
    const host = ref.current!
    const cancel = mountMemorySources(host, user, id, () => host.isConnected)
    return () => { cancel(); host.replaceChildren() }
  }, [user, id])
  return <section ref={ref} className="memory-sources" aria-label={tr('溯源')} />
}

function Important({ memory }: { memory: Required<ImportantMemoryResponse> }) {
  const state = memory.lifecycle
  return <section className="card important-memory-detail" aria-label={tr('临时重要记忆详情')}>
    <div className="card-head"><div className="section-title">{tr('临时重要记忆')}</div><Status value={state.status} label={state.status === 'valid' ? tr('有效') : undefined} /></div>
    <div className="card-body"><div className="important-memory-summary"><span title={memory.path}>{memory.path}</span><span>{fmtBytes(memory.size)}</span><span>{time(memory.updated_at, true)}</span></div>
      <p className="important-memory-status">{state.reason} · {tr(state.prompt_eligible ? '可注入' : '暂不注入')}</p>
      <div className="textarea memory-document-preview important-memory-preview"><Doc content={memory.content || tr('_暂无内容_')} /></div></div></section>
}

function MemorySearch({ submit }: { submit: (q: string) => void }) {
  const [value, setValue] = useState('')
  const composing = useRef(false)
  const input = useRef<HTMLInputElement>(null)
  const apply = (text: string) => { submit(text.trim().toLowerCase()); input.current?.focus() }
  return <form className="search-box memory-search-box" role="search" aria-label={tr('搜索记忆内容…')}
    onSubmit={e => { e.preventDefault(); if (!composing.current) apply(value) }}>
    <input type="search" className="input" ref={input} placeholder={tr('搜索记忆内容…')} aria-label={tr('搜索记忆内容…')} value={value}
      onChange={e => setValue(e.target.value)} onCompositionStart={() => { composing.current = true }} onCompositionEnd={() => { composing.current = false }}
      onKeyDown={e => { if (e.key === 'Enter' && (composing.current || e.nativeEvent.isComposing || e.keyCode === 229)) e.preventDefault() }} />
    <button type="button" className="search-clear" hidden={!value} aria-label={tr('清除搜索')} onClick={() => { setValue(''); apply('') }}><Icon name="close" small /></button>
    <button type="submit" className="memory-search-submit" aria-label={tr('搜索')}><Icon name="search" small /></button></form>
}

export function MemoryView({ user, initial, data, important }: {
  user: string; initial: string; data: MemorySummaryResponse; important: Required<ImportantMemoryResponse>
}) {
  const [tier, setTier] = useState<Tier>(Object.hasOwn(tiers, initial) ? initial as Tier : 'seven_days')
  const [query, setQuery] = useState('')
  const [sort, setSort] = useState('updated_at')
  const [filename, select] = useState('')
  const selection = useRef(0)
  const [mode, setMode] = useState('preview')
  const [draft, setDraft] = useState<string>()
  const items = data.items.filter(m => m.tier === tier && (m.preview + m.filename).toLowerCase().includes(query))
  const { visible, pager, reset } = usePage(items.sort((a, b) => sort === 'weight' ? b.weight - a.weight : sort === 'created_at'
    ? Date.parse(a.created_at) - Date.parse(b.created_at) : Date.parse(b.updated_at) - Date.parse(a.updated_at)))
  const selected = data.items.find(m => m.tier === tier && m.filename === filename)
  const doc = useQuery({ queryKey: ['memory', user, tier, filename], enabled: !!selected, retry: false, refetchOnWindowFocus: false,
    queryFn: ({ signal }) => api.getMemoryItem(user, tier, filename, signal) })
  const item = doc.data
  const content = draft ?? item?.content ?? ''
  const dirty = draft !== undefined && draft !== item?.content
  const choose = (name: string) => { selection.current++; select(name); setDraft(undefined); setMode('preview') }
  const isImportant = tier === 'important'
  return <><PageHead title={tr('记忆')} desc="不同来源的会话共享当前用户的记忆。七日、一月、半年记忆按不同日期出现次数累计权重；编辑后 +1 且同日最多一次。永久记忆不加权；普通记忆不能降级。">
    <button className="btn btn-outline" onClick={() => dirty ? toast(tr('请先保存或恢复当前编辑。'), { kind: 'warning' }) : reviewMemory(data.items)}><Icon name="layers" small />{tr('记忆整理')}</button>
    <button className="btn btn-outline" onClick={() => void refreshPage()}><Icon name="refresh" small />{tr('重新读取')}</button>
    <button className="btn btn-primary" onClick={() => openNewMemory(user)}><Icon name="plus" small />{tr('新建长期记忆')}</button></PageHead>
    <div className={'split-narrow memory-layout' + (isImportant ? ' is-important' : '')}>
      <div className="editor-panel" style={{ position: 'sticky', top: 'var(--s-4)' }}><div className="editor-head"><div className="editor-title">{tr('记忆分栏')}</div><span className="badge">{data.summary.total} {tr('片段')}</span></div>
        <div className="memory-tiers" style={{ padding: 'var(--s-2)' }}>{(Object.keys(tiers) as Tier[]).map(key => <button key={key} className="tier-item" aria-pressed={tier === key}
          onClick={() => { if (key === tier) return; setTier(key); choose(''); reset(); if (!weighted(key) && sort === 'weight') setSort('updated_at') }}>
          <span className="tier-glyph"><Icon name={tiers[key][1]} small /></span><span style={{ flex: 1, minWidth: 0 }}><span className="tier-name">{tr(tiers[key][0])}</span>
            <span className="faint" style={{ fontSize: 'var(--t-2xs)' }}>{tr(tiers[key][2])}</span></span>
          <span className={'tier-count' + (key === 'important' ? ' is-accent' : '')}>{key === 'important' ? tr('1 文件') : data.summary[key] ?? 0}</span></button>)}</div></div>
      <div>{isImportant && <Important memory={important} />}<div hidden={isImportant} className="card" style={{ overflow: 'hidden' }}>
        <div className="card-head memory-list-head"><div className="section-title">{tr(tiers[tier][0])}<span className="section-count">{items.length}</span></div>
          <div className="memory-list-controls"><MemorySearch submit={q => { setQuery(q); reset() }} />
            <select className="select filter-select" aria-label={tr('记忆排序')} value={sort} onChange={e => setSort(e.target.value)}>
              <option value="updated_at">{tr('按更新时间')}</option><option value="created_at">{tr('按最早时间')}</option>{weighted(tier) && <option value="weight">{tr('按权重')}</option>}</select></div></div>
        {!visible.length && <Empty title={tr('当前记忆栏暂无内容')} desc="可以切换其他记忆栏或重新读取数据。" icon="memory" />}
        <div className="list memory-fragment-list" style={{ padding: 'var(--s-2)' }}>{visible.map(m => <div key={m.filename} className={'list-row' + (selected === m ? ' is-active' : '')}
          style={{ alignItems: 'flex-start', padding: '10px var(--s-3)' }} onClick={() => { if (m !== selected) choose(m.filename) }}>
          <div style={{ flex: 1, minWidth: 0 }}><div style={{ display: 'flex', gap: 8 }}><span className="lr-title">{m.preview.slice(0, 34)}{m.preview.length > 34 && '…'}</span>
            {weighted(tier) && m === selected && item?.weighted_today && <span className="badge badge-warning" title={tr('今日权重已锁定')}>{tr('权重锁')}</span>}</div>
            <div style={{ fontSize: 'var(--t-xs)', display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflow: 'hidden' }}>{m.preview}</div>
            <div className="faint" style={{ display: 'flex', gap: 6, alignItems: 'center', marginTop: 6, fontSize: 'var(--t-2xs)' }}><span className="mono">{m.filename}</span><div className="spacer" />
              {weighted(tier) && <><span>{tr('权重')}</span><span className="weight-bars">{[0,1,2,3,4].map(i => <span key={i} className={'weight-bar' + (i < Math.ceil(m.weight / 5) ? ' is-on' : '')} />)}</span><span>{m.weight}</span></>}
              <span>{fmtRelative(m.updated_at)}</span></div></div></div>)}</div>{pager}</div></div>
      <div hidden={isImportant}>{!isImportant && <div className="editor-panel"><div className="editor-head"><div><div className="editor-title">{selected ? selected.preview.slice(0,24) || tr('记忆') : tr('记忆正文')}</div>
        <div className="mono faint" style={{ fontSize: 'var(--t-2xs)' }}>{selected?.filename}</div></div></div>
        <div className="editor-body">{!selected ? <Empty title={tr('选择一条记忆')} icon="penLine" /> : <>
          {doc.error && <div className="banner banner-danger" role="alert">{doc.error.message}<button onClick={() => void doc.refetch()}>{tr('重新读取')}</button></div>}
          {item && <Meta rows={[[ '记忆类型', tr(tiers[tier][0])], ...(weighted(tier) ? [['当前权重', String(item.weight) + (item.weighted_today ? tr(' · 今日已加权') : '')] as [string, string]] : []),
            ['创建时间', time(item.created_at)], ['内容更新', time(item.content_updated_at)], ['最近使用', time(item.last_used_at)], ['进入本层', time(item.tier_entered_at)], ['过期时间', item.expires_at ? time(item.expires_at) : tr('不过期')]]} />}
          <div style={{ display: 'flex', alignItems: 'center', marginBottom: 'var(--s-3)' }}><div className="segments">{[['preview','预览'],['edit','编辑'],['sources','溯源']].map(([key,label]) =>
            <button key={key} className={'segment' + (key === mode ? ' is-active' : '')} aria-pressed={key === mode} disabled={key === 'edit' && !item} onClick={() => setMode(key)}>{tr(label)}</button>)}</div>
            <div className="spacer" />{dirty && <span className="badge badge-warning">{tr('有未保存修改')}</span>}</div>
          {mode === 'sources' ? <Sources user={user} id={tier + ':' + filename} /> : mode === 'edit' ? <textarea className="textarea mono editor-md memory-document-editor" spellCheck={false} value={content} onChange={e => { selection.current++; setDraft(e.target.value) }} /> :
            <div className="textarea memory-document-preview"><Doc content={content || tr('_暂无内容_')} /></div>}
        </>}</div>
        {selected && mode !== 'sources' && <div className="editor-foot"><button className="btn btn-danger btn-sm" onClick={async () => {
          if (await Overlay.confirm({ title: tr('删除此记忆'), description: tr('记忆文件、索引行与元数据将被一并清理。'), detail: filename, confirmLabel: tr('删除记忆'), tone: 'danger' }))
            await mutate(() => api.deleteMemory(user, tier, filename), tr('记忆已删除'), () => choose(''))
        }}><Icon name="trash" small />{tr('删除')}</button><div className="spacer" />
          <button className="btn btn-ghost btn-sm" disabled={doc.isFetching} onClick={async () => { const before = selection.current; if ((await doc.refetch()).isSuccess && before === selection.current) setDraft(undefined) }}>{tr('恢复')}</button>
          <button className="btn btn-primary btn-sm" disabled={!item || doc.isFetching || doc.isError} onClick={() => {
            if (!content.trim()) return toast(tr('记忆内容不能为空'), { kind: 'error' })
            const before = selection.current
            void mutate(() => api.putMemory(user, filename, content, tier), tr('记忆已保存'), () => { if (before === selection.current) choose('') })
          }}>{tr('保存')}</button></div>}
      </div>}</div></div></>
}
