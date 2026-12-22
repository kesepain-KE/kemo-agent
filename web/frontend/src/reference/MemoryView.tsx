import { SpringSelect } from '../components/SpringSelect'
import { manualRefresh } from './shared.js'
import { useEffect, useRef, useState } from 'react'
import { SelectionPill } from '../components/SelectionPill'
import { RatioMark } from '../components/MetricMotion'
import { useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ReferenceIcon as Icon } from '../components/KemoIcon'
import { t as tr } from '../i18n'
import * as api from '../api/client'
import type { MemorySummaryResponse, ImportantMemoryResponse } from '../types/api'
import { fmtBytes, fmtRelative, mutate, Overlay, refreshPage, toast } from './shared.js'
import { Doc, Empty, Meta, PageHead, Status, usePage } from './PageParts'
import { openNewMemory } from './memoryDialogs.js'
import { mountMemorySources } from './memorySources.js'

type Fragment = MemorySummaryResponse['items'][number]
const levels = ['low', 'medium', 'high']
const levelLabels = ['低', '中', '高']
const points = (value: string) => Array.from(value.replace(/\r\n?/g, '\n').trim()).length

function MemoryCatalog({ user, item, items }: { user: string; item: Fragment; items: Fragment[] }) {
  const [expanded, toggle] = useState(false)
  const [tags, setTags] = useState((item.tags ?? []).join('，'))
  const [priority, setPriority] = useState(item.importance ?? 'medium')
  const [target, setTarget] = useState('')
  const others = items.filter(row => row.id && row.id !== item.id && !row.paused)
  const other = others.find(row => row.id === target)
  const links = useQuery({ queryKey: ['memory', user, 'neighbors', item.id, item.revision],
    enabled: expanded && !!item.id, retry: false,
    queryFn: ({ signal }) => api.getMemoryNeighbors(user, item.id!, signal) })
  const save = (change: Record<string, unknown>) => mutate(() => api.setMemoryCatalog(user, {
    id: item.id, revision: item.revision, ...change,
  }), tr('记忆整理已保存'), () => toggle(false))
  return <div style={{ flexBasis: '100%' }}>
    <button className="btn btn-ghost btn-sm" aria-expanded={expanded} onClick={() => toggle(!expanded)}>
      {tr('标签与关联')} · {tr('重要度')} {tr(levelLabels[levels.indexOf(item.importance ?? 'medium')])}
    </button>
    {expanded && <div style={{ display: 'grid', gap: 8, paddingBlock: 8 }}>
      <label>{tr('重要度')} <SpringSelect className="select" value={priority} onChange={event => setPriority(event.target.value)}>
        {levels.map((level, i) => <option key={level} value={level}>{tr(levelLabels[i])}</option>)}
      </SpringSelect></label>
      <input className="input" aria-label={tr('记忆标签')} placeholder={tr('6～9 个真实标签，用逗号分隔')} value={tags} onChange={e => setTags(e.target.value)} />
      <button className="btn btn-outline btn-sm" onClick={() => void save(tags.trim() === (item.tags ?? []).join('，')
        ? { action: 'importance', importance: priority }
        : { action: 'classify', importance: priority, tags: tags.split(/[,，]/).map(t => t.trim()) })}>{tr('保存分类')}</button>
      <SpringSelect className="select" aria-label={tr('关联目标')} value={target} onChange={e => setTarget(e.target.value)}>
        <option value="">{tr('选择另一条记忆')}</option>
        {others.map(row => <option key={row.id} value={row.id}>{row.filename}</option>)}
      </SpringSelect>
      <button className="btn btn-outline btn-sm" disabled={!other} onClick={() => void save({
        action: 'link', target, target_revision: other?.revision, kind: 'related',
      })}>{tr('建立关联')}</button>
      {links.isError && <p role="alert">{links.error.message}</p>}
      {links.data?.matches.filter(edge => others.some(row => row.id === edge.id)).map(edge =>
        <div key={edge.id} style={{ overflowWrap: 'anywhere' }}>{edge.memory_ref}
          {edge.kind === 'related' && <button className="btn btn-ghost btn-sm" onClick={() => void save({
            action: 'unlink', target: edge.id, target_revision: edge.revision, kind: edge.kind,
          })}>{tr('解除关联')}</button>}
        </div>)}
    </div>}
  </div>
}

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

function Important({ user }: { user: string }) {
  const client = useQueryClient()
  const queryKey = ['memory', user, 'important']
  const query = useQuery({
    queryKey, queryFn: ({ signal }) => api.getImportantMemory(user, signal),
    retry: false, refetchOnWindowFocus: true,
    refetchInterval: q => q.state.data?.lifecycle?.refresh_status === 'running' ? 1500 : false,
  })
  const refresh = useMutation({
    mutationFn: () => api.refreshImportantMemory(user), retry: false,
    onSuccess: async () => {
      await client.cancelQueries({ queryKey })
      client.setQueryData<ImportantMemoryResponse>(queryKey, old => old?.lifecycle
        ? { ...old, lifecycle: { ...old.lifecycle, refresh_status: 'running' } } : old)
      await client.invalidateQueries({ queryKey })
    },
    onError: () => { void client.invalidateQueries({ queryKey }) },
  })
  const memory = query.data
  const state = memory?.lifecycle
  const progress = state?.refresh_status
  const busy = refresh.isPending || progress === 'running'
  const warning = state?.warning_only
  const label = warning ? '依据有变' : state?.status === 'valid' ? '有效' : state?.status === 'untracked' ? '未校验' : '待重建'
  const injection = state?.injection_mode === 'disabled' ? '已关闭注入' : state?.injection_mode === 'budget' ? '注入预算不足'
    : !state?.prompt_eligible ? '暂不注入' : warning ? '带提示注入' : '正常注入'
  return <section className="card important-memory-detail" aria-label={tr('临时重要记忆详情')}>
    <div className="card-head">
      <div className="section-title">{tr('临时重要记忆')}</div>
      <div className="important-memory-actions">
        <button className="btn btn-outline btn-sm" disabled={busy || !memory || query.isError}
          title={tr('调用模型重建热画像，会产生模型用量。')} onClick={() => refresh.mutate()}>
          <Icon name="refresh" small />{tr(busy ? '正在更新…' : '更新临时重要记忆')}
        </button>
        {state && !query.isError && <Status value={warning ? 'waiting' : state.status === 'valid' ? 'success' : state.status} label={tr(label)} />}
      </div>
    </div>
    <div className="card-body">
      {query.isError ? <div className="banner banner-danger" role="alert">{tr('状态读取失败')} <button className="btn btn-ghost btn-sm" onClick={() => void manualRefresh(() => query.refetch(), 'read')}>{tr('重新读取')}</button></div>
        : refresh.isError && !busy ? <p role="alert">{tr('无法确认更新请求，请重新读取状态。')}</p>
        : !busy && (progress === 'failed' || progress === 'interrupted') ? <p role="alert">{tr('更新未完成，已保留原内容。请重试。')}</p>
        : null}
      {memory && <>
        <div className="important-memory-summary"><span title={memory.path}>{memory.path}</span><span>{fmtBytes(memory.size)}</span><span>{time(memory.updated_at, true)}</span>
          {!busy && !query.isError && !refresh.isError && (state?.classification_pending
            ? <span role="status">{tr('待分类 {count} 条', { count: state.classification_pending })}</span>
            : progress === 'completed' && <span role="status">{tr('上次更新已完成')}</span>)}
        </div>
        {state && !query.isError && <p className="important-memory-status">{state.reason.split('；').map(part => tr(part.endsWith('。') ? part : part + '。')).join(' ')} · {tr(injection)}</p>}
        <div className="textarea memory-document-preview important-memory-preview"><Doc content={memory.content || tr('_暂无内容_')} /></div>
      </>}
    </div>
  </section>
}

function MemorySearch({ submit, input }: { input: React.RefObject<HTMLInputElement | null>; submit: (q: string) => void }) {
  const [value, setValue] = useState('')
  const composing = useRef(false)
  const apply = (text: string) => { submit(text.trim()); input.current?.focus() }
  return <form className="search-box memory-search-box" role="search" aria-label={tr('搜索记忆内容…')}
    onSubmit={e => { e.preventDefault(); if (!composing.current) apply(value) }}>
    <input type="search" className="input" ref={input} placeholder={tr('搜索记忆内容…')} aria-label={tr('搜索记忆内容…')} value={value}
      onChange={e => { setValue(e.target.value); if (!e.target.value && !composing.current) submit('') }} onCompositionStart={() => { composing.current = true }} onCompositionEnd={() => { composing.current = false }}
      onKeyDown={e => { if (e.key === 'Enter' && (composing.current || e.nativeEvent.isComposing || e.keyCode === 229)) e.preventDefault() }} />
    <button type="button" className="search-clear" hidden={!value} aria-label={tr('清除搜索')} onClick={() => { setValue(''); apply('') }}><Icon name="close" small /></button>
    <button type="submit" className="memory-search-submit" aria-label={tr('搜索')}><Icon name="search" small /></button></form>
}

export function MemoryView({ user, initial, data }: {
  user: string; initial: string; data: MemorySummaryResponse
}) {
  const [, setParams] = useSearchParams()
  const [tier, setTier] = useState<Tier>(Object.hasOwn(tiers, initial) ? initial as Tier : 'seven_days')
  const searchInput = useRef<HTMLInputElement>(null)
  const [query, setQuery] = useState('')
  const [sort, setSort] = useState('updated_at')
  const [filename, select] = useState('')
  const selection = useRef(0)
  const [mode, setMode] = useState('preview')
  const [draft, setDraft] = useState<string>()
  const search = useQuery({
    queryKey: ['memory', user, 'summary-search', query],
    enabled: !!query && tier !== 'important',
    queryFn: ({ signal }) => api.getMemorySummary(user, signal, query),
    retry: false, refetchOnWindowFocus: false, gcTime: 0,
  })
  const results = query ? search.data : data
  const items = results?.items.filter(m => m.tier === tier) ?? []
  const { visible, pager, reset } = usePage(items.sort((a, b) => sort === 'importance' ? levels.indexOf(b.importance ?? 'medium') - levels.indexOf(a.importance ?? 'medium') : sort === 'weight' ? b.weight - a.weight : sort === 'created_at'
    ? Date.parse(a.created_at) - Date.parse(b.created_at) : Date.parse(b.updated_at) - Date.parse(a.updated_at)))
  const selected = items.find(m => m.filename === filename)
    ?? data.items.find(m => m.tier === tier && m.filename === filename)
  const doc = useQuery({ queryKey: ['memory', user, tier, filename], enabled: !!selected && !selected.paused, retry: false, refetchOnWindowFocus: false,
    queryFn: ({ signal }) => api.getMemoryItem(user, tier, filename, signal) })
  const item = selected?.paused ? undefined : doc.data
  const content = draft ?? item?.content ?? ''
  const dirty = draft !== undefined && draft !== item?.content
  const choose = (name: string) => { selection.current++; select(name); setDraft(undefined); setMode('preview') }
  const isImportant = tier === 'important'
  return <><PageHead title={tr('记忆')}>
    <button className="btn btn-outline" onClick={() => void refreshPage('read')}><Icon name="refresh" small />{tr('重新读取')}</button>
    <button className="btn btn-primary" onClick={() => openNewMemory(user)}><Icon name="plus" small />{tr('新建长期记忆')}</button></PageHead>
    <div className={'split-narrow memory-layout' + (isImportant ? ' is-important' : '')}>
      <div className="editor-panel" style={{ position: 'sticky', top: 'var(--s-4)' }}><div className="editor-head"><div className="editor-title">{tr('记忆分栏')}</div><span className="badge">{data.summary.total} {tr('片段')}</span></div>
        <div className="memory-tiers pill-host" style={{ padding: 'var(--s-2)' }}>
          <SelectionPill value={tier} />{(Object.keys(tiers) as Tier[]).map(key => <button key={key} className="tier-item" aria-pressed={tier === key}
          onClick={() => {
            if (key === tier) return
            if (key === 'important' || isImportant) {
              setParams(params => { params.set('tier', key); return params }, { replace: true })
            }
            setTier(key); choose(''); reset()
            if (!weighted(key) && sort === 'weight') setSort('updated_at')
          }}>
          <span className="tier-glyph"><Icon name={tiers[key][1]} small /></span><span style={{ flex: 1, minWidth: 0 }}><span className="tier-name">{tr(tiers[key][0])}</span>
            <span className="faint" style={{ fontSize: 'var(--t-2xs)' }}>{tr(tiers[key][2])}</span></span>
          <span className={'tier-count' + (key === 'important' ? ' is-accent' : '')}>{key === 'important'
            ? tr('1 文件') : query && results && !isImportant
              ? `${results.summary[key] ?? 0} / ${data.summary[key] ?? 0}` : data.summary[key] ?? 0}</span></button>)}</div></div>
      <div>{isImportant && <Important key={user} user={user} />}<div hidden={isImportant} className="card" style={{ overflow: 'hidden' }}>
        <div className="card-head memory-list-head linked-head" data-linked={!!query && !!results}>
          <div className="section-title"><RatioMark count={items.length} total={query && tier !== 'important' ? data.summary[tier] : data.summary.total} />
            {tr(tiers[tier][0])}<span className="section-count" key={tier + ':' + items.length}>{query && !results ? '—' : items.length}</span></div>
          <div className="memory-list-controls"><MemorySearch input={searchInput} submit={q => {
            if (q && q === query) void search.refetch()
            else setQuery(q)
            reset()
          }} />
            <SpringSelect className="select filter-select" aria-label={tr('记忆排序')} value={sort} onChange={e => setSort(e.target.value)}>
              <option value="updated_at">{tr('按更新时间')}</option><option value="importance">{tr('按重要度')}</option><option value="created_at">{tr('按最早时间')}</option>{weighted(tier) && <option value="weight">{tr('按权重')}</option>}</SpringSelect></div></div>
        {query && search.isPending ? <p role="status">{tr('正在加载{kind}', { kind: tr('记忆') })}</p>
          : query && search.isError ? <div className="banner banner-danger" role="alert">{search.error.message}
            <button onClick={() => void manualRefresh(() => search.refetch(), 'read')}>{tr('重新读取')}</button></div>
          : !visible.length && (query
            ? <Empty title={tr('没有匹配的{kind}', { kind: tr(tiers[tier][0]) })} icon="memory"
                action={<button className="btn btn-outline" onClick={() => searchInput.current?.select()}>{tr('搜索')}</button>} />
            : <Empty title={tr('当前记忆栏暂无内容')} desc="可以切换其他记忆栏或重新读取数据。" icon="memory"
                action={<button className="btn btn-outline" onClick={() => void refreshPage('refresh')}>{tr('刷新')}</button>} />)}
        <div className="list memory-fragment-list" style={{ padding: 'var(--s-2)' }}>{visible.map(m => <div key={m.filename} className={'list-row' + (selected === m ? ' is-active' : '')}
          role="button" tabIndex={0} aria-pressed={selected === m}
          onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); if (m !== selected) choose(m.filename) } }}
          style={{ alignItems: 'flex-start', padding: 'var(--list-pad) var(--s-3)' }} onClick={() => { if (m !== selected) choose(m.filename) }}>
          <div style={{ flex: 1, minWidth: 0 }}><div style={{ display: 'flex', gap: 8 }}><span className="lr-title">{m.paused ? tr('已暂停') : Array.from(m.preview).slice(0, 34).join('')}{Array.from(m.preview).length > 34 && '…'}</span>
            {weighted(tier) && m === selected && item?.weighted_today && <span className="badge badge-warning" title={tr('今日权重已锁定')}>{tr('权重锁')}</span>}</div>
            <div style={{ fontSize: 'var(--t-xs)', display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflow: 'hidden' }}>{m.preview}</div>
            <div className="faint" style={{ display: 'flex', gap: 6, alignItems: 'center', marginTop: 6, fontSize: 'var(--t-2xs)' }}><span className="mono">{m.filename}</span><div className="spacer" />
              {weighted(tier) && <><span>{tr('权重')}</span><span className="weight-bars">{[0,1,2,3,4].map(i => <span key={i} className={'weight-bar' + (i < Math.ceil(m.weight / 5) ? ' is-on' : '')} />)}</span><span>{m.weight}</span></>}
              <span>{fmtRelative(m.updated_at)}</span></div></div></div>)}</div>{pager}</div></div>
      <div hidden={isImportant}>{!isImportant && <div className="editor-panel"><div className="editor-head"><div><div className="editor-title">{selected ? Array.from(selected.preview).slice(0, 24).join('') || tr('记忆') : tr('记忆正文')}</div>
        <div className="mono faint" style={{ fontSize: 'var(--t-2xs)' }}>{selected?.filename}</div></div></div>
        <div className="editor-body">{!selected ? <Empty title={tr('选择一条记忆')} icon="penLine" /> : <>
          {doc.error && <div className="banner banner-danger" role="alert">{doc.error.message}<button onClick={() => void manualRefresh(() => doc.refetch(), 'read')}>{tr('重新读取')}</button></div>}
          {selected?.id && <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center', marginBottom: 10 }}>
            {!selected.paused && !dirty && <MemoryCatalog key={selected.id + ':' + selected.revision} user={user} item={selected} items={data.items} />}
            {(selected.tags ?? []).map(label => <span className="badge" key={label}>{label}</span>)}
            <button className="btn btn-outline btn-sm" disabled={dirty} onClick={() => void mutate(() => api.setMemoryCatalog(user, {
              id: selected.id, revision: selected.revision, action: selected.paused ? 'resume' : 'pause',
            }), tr(selected.paused ? '已恢复使用' : '已暂停使用'), () => choose(''))}>{tr(selected.paused ? '恢复使用' : '暂停使用')}</button>
            {mode === 'edit' && <span className="faint">{points(content)} / 4000</span>}
          </div>}
          {item && <Meta rows={[[ '记忆类型', tr(tiers[tier][0])], ...(weighted(tier) ? [['当前权重', String(item.weight) + (item.weighted_today ? tr(' · 今日已加权') : '')] as [string, string]] : []),
            ['创建时间', time(item.created_at)], ['内容更新', time(item.content_updated_at)], ['最近使用', time(item.last_used_at)], ['进入本层', time(item.tier_entered_at)], ['过期时间', item.expires_at ? time(item.expires_at) : tr('不过期')]]} />}
          <div style={{ display: 'flex', alignItems: 'center', marginBottom: 'var(--s-3)' }}><div className="segments">{[['preview','预览'],['edit','编辑'],['sources','溯源']].map(([key,label]) =>
            <button key={key} className={'segment' + (key === mode ? ' is-active' : '')} aria-pressed={key === mode} disabled={key === 'edit' && !item} onClick={() => setMode(key)}>{tr(label)}</button>)}</div>
            <div className="spacer" />{dirty && <span className="badge badge-warning">{tr('有未保存修改')}</span>}</div>
          {selected.paused ? <p role="status">{tr('此记忆已暂停使用，恢复前不参与检索和画像。')}</p> : mode === 'sources' ? <Sources user={user} id={tier + ':' + filename} /> : mode === 'edit' ? <textarea className="textarea mono editor-md memory-document-editor" spellCheck={false} value={content} onChange={e => { selection.current++; setDraft(e.target.value) }} /> :
            <div className="textarea memory-document-preview"><Doc content={content || tr('_暂无内容_')} /></div>}
        </>}</div>
        {selected && mode !== 'sources' && <div className="editor-foot"><button className="btn btn-danger btn-sm" onClick={async () => {
          if (await Overlay.confirm({ title: tr('删除此记忆'), description: tr('停止使用并清理该记忆及其索引，阻止已登记的旧证据重建。原对话和外部备份不会一并删除。'), detail: filename, confirmLabel: tr('删除记忆'), tone: 'danger' }))
            await mutate(() => api.deleteMemory(user, tier, filename), tr('记忆已删除'), () => choose(''))
        }}><Icon name="trash" small />{tr('删除')}</button><div className="spacer" />
          <button className="btn btn-ghost btn-sm" disabled={selected.paused || doc.isFetching} onClick={async () => { const before = selection.current; if ((await doc.refetch()).isSuccess && before === selection.current) setDraft(undefined) }}>{tr('恢复')}</button>
          <button className="btn btn-primary btn-sm" disabled={!item || doc.isFetching || doc.isError || !content.trim() || points(content) > 4000} onClick={() => {
            if (!content.trim()) return toast(tr('记忆内容不能为空'), { kind: 'error' })
            const before = selection.current
            void mutate(() => api.putMemory(user, filename, content, tier), tr('记忆已保存'), () => { if (before === selection.current) choose('') })
          }}>{tr('保存')}</button></div>}
      </div>}</div></div></>
}
