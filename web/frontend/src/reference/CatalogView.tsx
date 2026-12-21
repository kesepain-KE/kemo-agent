import { manualRefresh } from './shared.js'
import { SelectionPill } from '../components/SelectionPill'
import { CountUp } from '../components/MetricMotion'
import { SaveButton } from '../components/SaveButton'
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import * as api from '../api/client'
import type { AgentsResponse, SkillCatalogItem, SkillsResponse } from '../types/api'
import { t as tr } from '../i18n'
import { ReferenceIcon as Icon } from '../components/KemoIcon'
import { chooseFile, copyText, downloadUrl, mutate, navigate, Overlay, refreshPage } from './shared.js'
import { Doc, Empty, Meta, PageHead, SearchBox, usePage } from './PageParts'

const layers = { all: '全部', global: '全局层', user: '用户层' }
const categories = { all: '全部技能', builtin: '基础插件', shared: '共享技能', agent_generated: '智能体生成', user_created: '用户自建' }
type Agent = AgentsResponse['agents'][number]
const agentId = (a: Agent) => a.source + ':' + a.name
const flex = { flex: 1, minWidth: 0 }
const line = { display: 'flex', alignItems: 'center', gap: 6 }
const muted = { fontSize: 'var(--t-xs)', color: 'var(--text-tertiary)', marginTop: 4 }

function Stats({ rows }: { rows: [string, number, string, string?][] }) {
  return <div className="stat-row">{rows.map(([label, value, icon, foot]) => <div className="stat" key={label}>
    <div className="stat-label"><Icon name={icon} small />{tr(label)}</div>
    <div className="stat-value" style={{ color: icon === 'checkCircle' ? 'var(--success)' : undefined }}><CountUp value={value} /></div>
    {foot && <div className="stat-foot">{tr(foot)}</div>}</div>)}</div>
}

function useCatalog<T>(items: T[], labels: Record<string, string>, counts: Record<string, number>,
  category: (item: T) => string, id: (item: T) => string, search: (item: T) => string, placeholder: string) {
  const [group, setGroup] = useState('all')
  const [query, setQuery] = useState('')
  const [selected, select] = useState('')
  const rows = items.filter(item => (group === 'all' || category(item) === group) && search(item).toLowerCase().includes(query.toLowerCase()))
  const { visible, pager, reset } = usePage(rows)
  const current = visible.find(item => id(item) === selected) ?? visible[0]
  const tabs = <div className="tabs pill-host"><SelectionPill value={group} />{Object.entries(labels).map(([key, label]) => <button key={key}
    className={'tab' + (key === group ? ' is-active' : '')} aria-pressed={key === group}
    onClick={() => { setGroup(key); reset() }}>{tr(label)}<span className="tab-count">{counts[key === 'all' ? 'total' : key] ?? 0}</span></button>)}</div>
  const input = <SearchBox value={query} placeholder={tr(placeholder)} update={q => { setQuery(q); reset() }} />
  const emptyAction = group !== 'all' || query
    ? <button className="btn btn-outline" onClick={() => { setGroup('all'); setQuery(''); reset() }}>{tr('清除筛选')}</button>
    : <button className="btn btn-outline" onClick={() => void refreshPage('read')}>{tr('重新读取')}</button>
  return { visible, current, select, pager, tabs, input, emptyAction, count: rows.length, query }
}

function Refresh() {
  return <button className="btn btn-outline" onClick={() => void refreshPage('refresh')}><Icon name="refresh" small />{tr('刷新')}</button>
}

function Enabled({ value }: { value: boolean }) {
  return <span className={value ? 'badge badge-success' : 'badge'}>{tr(value ? '已启用' : '已停用')}</span>
}

export function AgentsView({ user, data }: { user: string; data: AgentsResponse }) {
  const s = data.summary
  const list = useCatalog(data.agents, layers, s, a => a.source, agentId, a => a.name + a.description, '搜索子智能体名称或描述…')
  const a = list.current
  return <>
    <PageHead title={tr('子智能体')}><Refresh /></PageHead>
    {list.tabs}
    <Stats rows={[['已发现', s.total, 'agents', '全局层 + 用户层'], ['已启用', s.enabled, 'checkCircle', '参与主智能体调度'],
      ['全局层', s.global, 'globe', '内置，不可删除'], ['用户层', s.user, 'user', '可删除整包']]} />
    <div className="split agents-split"><div><div className="toolbar">{list.input}</div>
      {!a && <Empty action={list.emptyAction} title={tr('没有找到匹配的子智能体')} desc="调整搜索词或切换层级后重试。" icon="agents" />}
      <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--s-3)' }}>{list.visible.map(item =>
        <div key={agentId(item)} role="button" tabIndex={0} aria-pressed={item === a}
          onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); list.select(agentId(item)) } }}
          className={'agent-item' + (item === a ? ' is-active' : '')} onClick={() => list.select(agentId(item))}>
          <div className="agent-avatar"><Icon name={item.source === 'global' ? 'globe' : 'user'} small /></div>
          <div style={flex}><div style={line}><span>{item.name}</span><span className="badge badge-outline">v{item.version}</span><Enabled value={item.enabled} /></div>
            <div style={muted}>{item.description}</div><div style={{ ...line, ...muted }}><span className={'scope-tag scope-' + item.source}>{tr(layers[item.source])}</span>
              <span>{tr('执行器')} {item.executor}</span><span>{tr('模型档')} {item.model_profile}</span></div></div>
          <button className="chip-x" aria-label={tr('复制名称')} onClick={e => { e.stopPropagation(); void copyText(item.name) }}><Icon name="copy" small /></button>
        </div>)}</div>{list.pager}</div>
      <div className="editor-panel">{!a ? <Empty title={tr('暂无可查看的子智能体')} desc="当前层级中没有符合条件的子智能体。" icon="agents" /> : <>
        <div className="editor-head"><div style={flex}><div className="editor-title">{a.name}</div><div style={muted}>v{a.version} · {a.root}</div></div><Enabled value={a.enabled} /></div>
        <div className="editor-body"><Meta rows={[
          ['来源层级', tr(a.source === 'global' ? '全局层（内置）' : '用户层')], ['执行器', a.executor], ['执行方式', a.execution],
          ['模型档位', a.model_profile], ['暴露方式', a.exposure], ['注册目录', a.root]]} />
          {[[tr('描述'), a.description], [tr('触发文档'), a.trigger || tr('（未声明触发条件）')], [tr('配置与规则'), a.rules || tr('（未声明规则）')]].map(([title, content]) =>
            <div className="doc-block" key={title}><div className="doc-label">{title}</div><div className="doc-content"><Doc content={content} /></div></div>)}</div>
        <div className="editor-foot">{a.source === 'user' ? <button className="btn btn-danger btn-sm" onClick={async () => {
          if (await Overlay.confirm({ title: tr('删除用户子智能体'), description: tr('会永久删除该用户的整个包目录，包括配置文件与文档。内置全局层不可删除。'), detail: a.root, confirmLabel: tr('永久删除'), tone: 'danger' }))
            await mutate(() => api.deleteUserAgent(user, a.name), tr('已删除用户子智能体'))
        }}><Icon name="trash" small />{tr('删除用户包')}</button> : <span style={muted}>{tr('全局层内置子智能体不可通过用户接口删除。')}</span>}
          <div className="spacer" /><button className="btn btn-ghost btn-sm" onClick={() => void copyText(a.name)}><Icon name="copy" small />{tr('复制名称')}</button>
          <button className="btn btn-ghost btn-sm" onClick={() => navigate('/chat', { prompt: `请使用子智能体 ${a.name}，先向我确认需要执行的目标。` })}>{tr('手动触发')}</button></div>
      </>}</div></div></>
}

function Toggle({ user, item, label }: { user: string; item: SkillCatalogItem; label: string }) {
  const [saving, setSaving] = useState(false)
  return <button role="switch" className={'switch' + (item.enabled ? ' is-on' : '')} aria-label={tr(label)} aria-checked={item.enabled} disabled={saving}
    onClick={async e => {
      e.stopPropagation(); setSaving(true)
      try { await mutate(() => api.setSkillEnabled(user, item.category, item.name, !item.enabled), tr(item.enabled ? '技能已禁用' : '技能已启用')) }
      finally { setSaving(false) }
    }} />
}

export function SkillsView({ user, data }: { user: string; data: SkillsResponse }) {
  const summary = data.catalog_summary
  const list = useCatalog(data.items, categories, summary, s => s.category, s => s.id, s => [s.name, s.title, s.description, s.path].join(' '), '按名称、描述或路径搜索…')
  return <><PageHead title={tr('工具与技能')}>
    <button className="btn btn-outline" onClick={() => chooseFile('.zip', 32, file => mutate(() => api.uploadUserSkills(user, file), tr('技能 ZIP 已导入')))}><Icon name="upload" small />{tr('导入技能 ZIP')}</button><Refresh /></PageHead>
    <Stats rows={[[ '注册总数', summary.total, 'package', '工具 + Prompt 技能'], ['已启用', summary.enabled, 'checkCircle'], ['可执行工具', summary.builtin, 'terminal', 'builtin 插件'], ['Prompt 技能', data.prompt_summary.registered, 'sparkles', `${data.prompt_summary.active} 项已激活`]]} />
    {list.tabs}<div className="split skills-split"><div><div className="card" style={{ overflow: 'hidden' }}>
      <div className="card-head"><div className="section-title">{tr('技能列表')}<span className="section-count">{tr('当前显示')} {list.visible.length} / {list.count} {tr('个项目')}</span></div>{list.input}</div>
      {!list.count && <Empty action={list.emptyAction} title={tr(list.query ? '没有找到匹配的技能' : '当前分类暂无技能')} desc={list.query ? '请尝试其他名称、描述或路径关键词。' : '该技能目录中尚未注册有效的 SKILL.md。'} icon="skills" />}
      <div className="list" style={{ display: 'flex', flexDirection: 'column', gap: 'var(--s-2)', padding: 'var(--s-2)' }}>{list.visible.map(s =>
        <div className={'skill-item' + (s === list.current ? ' is-active' : '')} key={s.id} onClick={() => list.select(s.id)}>
          <div className={s.category === 'builtin' ? 'file-icon' : 'file-icon is-image'}><Icon name={s.category === 'builtin' ? 'terminal' : 'sparkles'} small /></div>
          <div style={flex}><div style={line}><span>{s.title}</span><span className="skill-code">{s.name}</span>{s.version && s.version !== '—' && <span className="badge badge-outline">{s.version}</span>}</div>
            <div style={{ ...muted, overflow: 'hidden', whiteSpace: 'nowrap', textOverflow: 'ellipsis' }}>{s.description}</div>
            <div style={{ ...line, flexWrap: 'wrap', marginTop: 5 }}><span className={'scope-tag scope-' + (s.category === 'builtin' ? 'global' : s.category === 'shared' ? 'shared' : 'user')}>{tr(categories[s.category])}</span>
              {s.editable && <span className="badge">{tr('可编辑')}</span>}{s.toggleable && <span className="badge">{tr('可切换')}</span>}{s.downloadable && <span className="badge">{tr('可下载')}</span>}
              {s.memory_lifecycle?.status === 'stale' && <span className="badge badge-warning">{tr('来源已失效 · 待复核')}</span>}</div></div>
          {s.toggleable ? <Toggle item={s} user={user} label="启用开关" /> : <span style={muted}>{tr(s.enabled ? '内置' : '未启用')}</span>}</div>)}</div></div>{list.pager}</div>
      {list.current ? <SkillDetail key={list.current.id} user={user} item={list.current} /> : <Empty title={tr('暂无可查看的技能')} icon="skills" />}</div></>
}

function SkillDetail({ user, item: s }: { user: string; item: SkillCatalogItem }) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState<string>()
  const doc = useQuery({ queryKey: ['skills', user, s.category, s.name], queryFn: () => api.getSkillDocument(user, s.category, s.name), retry: false, refetchOnWindowFocus: false })
  const content = draft ?? doc.data?.content ?? ''
  const locked = !s.editable || !doc.data || doc.isError || doc.isFetching
  const source = s.memory_lifecycle
  return <div className="editor-panel"><div className="editor-head"><div style={flex}><div className="editor-title">{s.title}</div><div style={muted}>{s.path}</div></div><span className="skill-code">{s.name}</span></div>
    <div className="editor-body"><Meta rows={[
      ['分类', tr(categories[s.category])], ['版本', s.version || '—'], ['当前状态', tr(source?.status === 'stale' ? '来源已失效 · 待复核' : s.enabled ? '已启用' : '未启用')],
      ...(source ? [['记忆来源', source.sources.map(x => x.filename).join('、') + '；' + (source.reason || tr('来源有效'))] as [string, string]] : []), ['说明', <Doc content={s.description} />]]} />
      <div style={{ ...line, marginBottom: 'var(--s-3)' }}><div className="segments">
        <button className={'segment' + (editing ? '' : ' is-active')} onClick={() => setEditing(false)}>{tr('预览')}</button>
        <button className={'segment' + (editing ? ' is-active' : '')} disabled={locked} onClick={() => setEditing(true)}>{tr('编辑')}</button></div><div className="spacer" />
        {s.toggleable && <><span className="muted">{tr(s.enabled ? '已启用' : '已禁用')}</span><Toggle item={s} user={user} label="切换" /></>}</div>
      {editing && s.editable ? <textarea className="textarea mono" rows={16} spellCheck={false} value={content} onChange={e => setDraft(e.target.value)} /> :
        <div role="region" aria-label={tr('SKILL.md 预览')} aria-busy={doc.isLoading} className="doc-content skill-document-preview" tabIndex={0}>
          {doc.isLoading ? <div role="status">{tr('正在读取 SKILL.md…')}</div> : doc.error ? <div role="alert" className="banner banner-danger"><div>{doc.error.message}</div>
            <button className="btn btn-outline btn-sm" onClick={() => void manualRefresh(() => doc.refetch(), 'read')}>{tr('重新读取')}</button></div> : <Doc content={content || tr('SKILL.md 文件为空。')} />}</div>}</div>
    <div className="editor-foot"><div className="spacer" />
      {s.downloadable && <button className="btn btn-ghost btn-sm" onClick={() => downloadUrl(api.getSkillDownloadUrl(user, s.category, s.name))}><Icon name="download" small />{tr('下载 ZIP')}</button>}
      {s.editable && <button className="btn btn-danger btn-sm" onClick={async () => {
        if (await Overlay.confirm({ title: tr('删除技能包'), description: tr('删除的是整个技能包目录，不只是 SKILL.md。'), detail: s.path, confirmLabel: tr('删除整包'), tone: 'danger' }))
          await mutate(() => api.deleteSkill(user, s.category, s.name), tr('技能包已删除'))
      }}><Icon name="trash" small />{tr('删除')}</button>}
      <SaveButton size="small" label={tr('保存')} disabled={locked}
        onSave={() => mutate(() => api.putSkillDocument(user, s.category, s.name, content), tr('SKILL.md 已保存'))} /></div></div>
}
