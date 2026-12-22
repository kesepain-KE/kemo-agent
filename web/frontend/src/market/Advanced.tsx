import { SpringSelect } from '../components/SpringSelect'
import { manualRefresh, countRefresh } from '../reference/shared.js'
import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useLocation } from 'react-router-dom'
import { getUserFileDownloadUrl } from '../api/client'
import { GlobalConfirmDialog } from '../components/GlobalConfirmDialog'
import { t, useLanguage } from '../i18n'
import { KemoIcon } from '../components/KemoIcon'
import * as api from './api'
import { DownloadAction, MarketDialog, MarketDismiss, MarketPanel, MarketPanelRow, MarketProblem } from './shared'
import styles from './market.module.css'

const emptySource: api.SourceInput = { name: '', url: '', enabled: true }
const sourceLabels: Record<string, string> = {
  ready: '可用', pending: '等待刷新', stale: '旧快照', error: '来源不可用',
}

function SourceEditor({ user, source, onClose, onSaved }: {
  user: string; source?: api.Source; onClose: () => void; onSaved: () => void
}) {
  const [draft, setDraft] = useState<api.SourceInput>(source
    ? { name: source.name, url: source.url, enabled: source.enabled } : emptySource)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const [invalidUrl, setInvalidUrl] = useState(false)
  const save = async (event: FormEvent) => {
    event.preventDefault()
    if (busy) return
    const url = draft.url.trim()
    const parsed = api.httpUrl(url)
    if (!parsed || [...new URL(parsed).searchParams.keys()].some(key => /token|password|secret|credential|(?:api|access)[_-]?key|signature|authorization|^key$/i.test(key))) {
      setInvalidUrl(true); return
    }
    if (!draft.name.trim()) return
    setBusy(true); setError(null); setInvalidUrl(false)
    try { await api.saveSource(user, { ...draft, name: draft.name.trim(), url }, source?.id); onSaved(); onClose() }
    catch (cause) { setError(cause) }
    finally { setBusy(false) }
  }
  return <MarketDialog title={t(source ? '编辑索引源' : '新增索引源')} onClose={onClose} busy={busy}>
    <form className={styles.dialogBody} onSubmit={event => void save(event)}>
      <label className={styles.field}>{t('名称')}<input required value={draft.name} onChange={event => setDraft({ ...draft, name: event.target.value })} /></label>
      <label className={styles.field}>URL<input type="url" required value={draft.url} placeholder="https://"
        autoComplete="off" onChange={event => { setInvalidUrl(false); setDraft({ ...draft, url: event.target.value }) }} />
        <small>{t('支持商店 JSON 索引、含 kemo-index.json 的公开 GitHub 仓库，或显式内网 IP 索引（可带端口）。')}</small>
      </label>
      <label className={styles.check}><input type="checkbox" checked={draft.enabled}
        onChange={event => setDraft({ ...draft, enabled: event.target.checked })} />{t('启用')}</label>
      {invalidUrl && <p role="alert" className={styles.fieldError}>{t('请填写不含凭据的 HTTP 或 HTTPS 地址；内网来源须填写 IP，不能使用域名。')}</p>}
      {error != null && <MarketProblem error={error} />}
      <footer className={styles.dialogActions}>
        <MarketDismiss disabled={busy}>{t('取消')}</MarketDismiss>
        <button type="submit" className={styles.primaryButton} disabled={busy || !draft.name.trim()}>{t(busy ? '保存中…' : '保存')}</button>
      </footer>
    </form>
  </MarketDialog>
}

function AgentConfig({ user, settings, onSaved }: {
  user: string; settings: api.Settings; onSaved: () => Promise<void>
}) {
  const id = useId()
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>(null)
  const selected = settings.agents.find(agent => agent.name === (draft || settings.agent_name))
  const canChange = (name: string) => name !== settings.agent_name
    && settings.agents.some(agent => agent.name === name && agent.eligible)
  const save = async (name: string, enhanced?: boolean) => {
    if (busy || (enhanced === undefined && !canChange(name))) return
    setBusy(true); setError(null)
    try {
      await api.saveSettings(user, name, enhanced)
      await onSaved()
      setDraft('')
    } catch (cause) { setError(cause) }
    finally { setBusy(false) }
  }
  return <>
    <MarketPanelRow control={<label className={styles.check}>
      <input type="checkbox" checked={!!settings.enhanced_installer_enabled} disabled={busy}
        onChange={e => void save(settings.agent_name, e.target.checked)} />
      {t('允许增强部署')}
    </label>}>
      <strong>{t('外部依赖部署')}</strong>
      <p>{t('对整个实例生效。仅内置安装助手可用，每个包仍须单独确认。命令使用本机权限，不是沙箱。')}</p>
    </MarketPanelRow>
    <MarketPanelRow control={<div className={styles.agentControls}>
      <div className={styles.field}>
        <SpringSelect id={id} value={selected?.name ?? ''} disabled={busy}
          onChange={event => { setDraft(event.target.value); setError(null) }}>
          {!selected && <option value="" disabled>{t('未设置')}</option>}
          {settings.agents.map(agent => <option key={agent.name} value={agent.name} disabled={!agent.eligible}>
            {agent.name}{agent.eligible ? '' : ` · ${agent.reason || t('暂不可用')}`}
          </option>)}
        </SpringSelect>
      </div>
      <div className={styles.inlineActions}>
        <button type="button" disabled={busy || !selected || !canChange(selected.name)}
          onClick={() => selected && void save(selected.name)}>{t('保存')}</button>
        {canChange(settings.default_agent_name) && <button type="button" disabled={busy}
          onClick={() => void save(settings.default_agent_name)}>{t('恢复默认')}</button>}
      </div>
    </div>}>
      <label htmlFor={id}><strong>{t('安装代理')}</strong></label>
    </MarketPanelRow>
    {selected && <dl className={`${styles.facts} ${styles.agentFacts}`}>
      <div><dt>{t('模型')}</dt><dd>{selected.model || '—'}</dd></div>
      <div><dt>{t('版本')}</dt><dd>{selected.version || '—'}</dd></div>
      <div><dt>{t('执行模式')}</dt><dd>{selected.execution || '—'}</dd></div>
      <div><dt>{t('工具白名单')}</dt><dd>{selected.tools.join('、') || '—'}</dd></div>
    </dl>}
    {(selected?.input_schema || selected?.output_schema) && <details><summary>{t('输入与输出合同')}</summary>
      <pre className={styles.code}>{JSON.stringify({ input: selected.input_schema, output: selected.output_schema }, null, 2)}</pre>
    </details>}
    {error != null && <MarketProblem error={error} />}
  </>
}

function StatsView({ stats }: { stats: api.Stats }) {
  const language = useLanguage()
  const metrics = [
    ['安装成功', stats.succeeded], ['失败', stats.failed], ['已取消', stats.cancelled],
    ['更新次数', stats.updates], ['队列峰值', stats.queue_peak], ['平均耗时（秒）', stats.average_duration_seconds],
  ] as const
  return <dl className={styles.metricGrid}>{metrics.map(([label, value]) => <div key={label}>
    <dt>{t(label)}</dt><dd>{value?.toLocaleString(language, { maximumFractionDigits: 1 }) ?? '—'}</dd>
  </div>)}</dl>
}

export function Advanced({ user }: { user: string }) {
  const language = useLanguage()
  const client = useQueryClient()
  const { hash } = useLocation()
  const [editing, setEditing] = useState<api.Source | 'new' | null>(null)
  const [remove, setRemove] = useState<api.Source | null>(null)
  const [backup, setBackup] = useState<api.BackupPreview | null>(null)
  const [file, setFile] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState('')
  const [error, setError] = useState<unknown>(null)
  const upload = useRef<HTMLInputElement>(null)
  const key = api.marketKey(user)
  const sources = useQuery({ queryKey: [...key, 'sources'], queryFn: ({ signal }) => api.getSources(user, signal), retry: false })
  const settings = useQuery({ queryKey: [...key, 'settings'], queryFn: ({ signal }) => api.getSettings(user, signal), enabled: sources.isSuccess, retry: false })
  const stats = useQuery({ queryKey: [...key, 'stats'], queryFn: ({ signal }) => api.getStats(user, signal), enabled: sources.isSuccess, retry: false })
  const diagnostics = useQuery({ queryKey: [...key, 'diagnostics'], queryFn: ({ signal }) => api.getDiagnostics(user, signal), enabled: sources.isSuccess, retry: false })
  const available = sources.isSuccess
  const loading = sources.isPending || (available && (settings.isPending || stats.isPending || diagnostics.isPending))
  const installer = settings.data
  const canChooseAgent = installer?.enhanced_installer_enabled !== undefined || installer?.agents.some(agent => agent.eligible && agent.name !== installer.agent_name)
  useEffect(() => {
    if (hash === '#store-diagnostics' && !loading) document.getElementById('store-diagnostics')?.scrollIntoView()
  }, [hash, loading])
  const refresh = () => void client.invalidateQueries({ queryKey: key })
  const run = async (action: string, work: () => Promise<unknown>) => {
    if (busy) return
    setBusy(action); setError(null); setNotice('')
    try { await work() }
    catch (cause) { setError(cause) }
    finally { setBusy('') }
  }
  const modify = (source: api.Source, action: 'refresh' | 'remove' | 'toggle') => run('source', async () => {
    if (action === 'toggle') await api.saveSource(user, { name: source.name, url: source.url, enabled: !source.enabled }, source.id)
    else if (action === 'refresh') {
      try {
        await api.sourceAction(user, source.id, action)
        setNotice('已刷新发布索引')
      }
      finally { refresh() }
      return
    } else await api.sourceAction(user, source.id, action)
    setRemove(null); refresh()
  })
  return <section className={styles.section} aria-label={t('高级')}>
    <div className={styles.sectionHeading}><div><h2>{t('高级')}</h2><p>{t('管理索引源与本机市场数据。')}</p></div></div>
    {error != null && !remove && !backup && <MarketProblem error={error} />}
    {!!notice && <p className={styles.notice} role="status">{t(notice)}</p>}
    <div className="settings-content">
      <MarketPanel icon="globe" title={t('索引源')} description={t('由你决定从哪些来源发现能力。')}
        action={<button type="button" disabled={!available || !!busy} onClick={() => setEditing('new')}>
          <KemoIcon name="plus" />{t('新增索引源')}
        </button>}>
        {sources.isPending && <p className={styles.muted} role="status">{t('加载中…')}</p>}
        {sources.isError && <MarketProblem error={sources.error} retry={() => void sources.refetch()} />}
        {sources.data?.sources.length === 0 && <p className={styles.muted}>{t('暂无索引源')}</p>}
        {sources.data?.sources.map(source => <MarketPanelRow key={source.id} control={<div className={styles.inlineActions}>
          <button type="button" disabled={!!busy} onClick={() => setEditing(source)}>{t('编辑')}</button>
          <button type="button" disabled={!!busy} onClick={() => void modify(source, 'toggle')}>{t(source.enabled ? '停用' : '启用')}</button>
          <button type="button" disabled={!!busy || !source.enabled} onClick={() => { countRefresh(); void modify(source, 'refresh') }}>{t('刷新')}</button>
          <button type="button" disabled={!!busy} onClick={() => { setError(null); setRemove(source) }}>{t('删除')}</button>
        </div>}>
          <strong>{source.name}</strong>
          <span>{t(source.enabled ? '已启用' : '已禁用')} · {api.httpUrl(source.url) ? new URL(source.url).host : '—'}
            {' · '}{source.package_count ?? '—'}
            {source.enabled && source.status && ` · ${t(sourceLabels[source.status] ?? source.status)}`}</span>
          <span>{source.last_successful_at ? t('上次成功：{time}', {
            time: new Date(source.last_successful_at).toLocaleString(language),
          }) : t('尚未成功刷新')}</span>
          {source.last_error && <p className={styles.fieldError}>{source.last_error}</p>}
          {source.enabled && source.partial && <p className={styles.muted}>{t('发布索引中有部分来源或能力暂不可用。')}</p>}
        </MarketPanelRow>)}
      </MarketPanel>
      {(canChooseAgent || settings.isError) &&
        <MarketPanel icon="bot" title={t('安装／更新／卸载子智能体')} description={t('切换只影响新提交的任务。')}>
          {canChooseAgent && installer && <AgentConfig user={user} settings={installer} onSaved={async () => {
            await settings.refetch()
            void diagnostics.refetch()
          }} />}
          {settings.isError && <MarketProblem error={settings.error} retry={() => void settings.refetch()} />}
        </MarketPanel>}
      <MarketPanel icon="archive" title={t('备份与导入')}>
        <MarketPanelRow control={<div className={styles.inlineActions}>
          <button type="button" disabled={!available || !!busy} onClick={() => void run('export', async () => {
            const data = await api.exportBackup(user)
            setFile(data.relative_path)
          })}><KemoIcon name="download" size={15} />{t(busy === 'export' ? '正在生成备份…' : '生成备份')}</button>
          {!!file && <DownloadAction url={getUserFileDownloadUrl(user, 'download', file)}>{t('下载备份')}</DownloadAction>}
        </div>}>
          <strong>{t('导出备份')}</strong><span>{t('备份不包含密钥或私有运行数据。')}</span>
        </MarketPanelRow>
        <MarketPanelRow control={<>
          <input type="file" accept=".zip,application/zip" hidden ref={upload} aria-label={t('导入配置')} onChange={event => {
            const next = event.currentTarget.files?.[0]
            event.currentTarget.value = ''
            if (next) void run('preview', async () => setBackup(await api.previewBackup(user, next)))
          }} />
          <button type="button" disabled={!available || !!busy} onClick={() => upload.current?.click()}>{t(busy === 'preview' ? '加载中…' : '选择 ZIP')}</button>
        </>}>
          <strong>{t('导入配置')}</strong><span>{t('先预览变更和冲突，确认后才导入。')}</span>
        </MarketPanelRow>
      </MarketPanel>
      <MarketPanel icon="activity" title={t('安装统计')} description={t('本机安装统计与索引下载次数无关。')}>
        {stats.data && <StatsView stats={stats.data} />}
        {stats.isError && <MarketProblem error={stats.error} retry={() => void stats.refetch()} />}
      </MarketPanel>
      <MarketPanel icon="gauge" title={t('诊断')} id="store-diagnostics" description={t('诊断只读，不会自动修复或重放任务。')}
        action={<button type="button" disabled={!available || diagnostics.isFetching} onClick={() => void manualRefresh(() => diagnostics.refetch())}>{t('刷新')}</button>}>
        {diagnostics.data?.checks.map((item, i) => <MarketPanelRow key={i} control={<small className={styles.muted}>{item.status}</small>}>
          <strong>{item.name}</strong>
          {item.detail && <span>{item.detail}</span>}{item.suggestion && <span>{item.suggestion}</span>}
        </MarketPanelRow>)}
        {diagnostics.isError && <MarketProblem error={diagnostics.error} retry={() => void diagnostics.refetch()} />}
      </MarketPanel>
    </div>
    {editing && <SourceEditor user={user} source={editing === 'new' ? undefined : editing} onSaved={refresh} onClose={() => setEditing(null)} />}
    <GlobalConfirmDialog open={!!remove} title={t('删除索引源？')} description={t('删除来源不会卸载已安装的能力。')}
      detail={remove?.name} icon={<KemoIcon name="trash" size={19} />} tone="danger" confirmLabel={t('删除')}
      pending={busy === 'source'} error={error != null && remove ? api.marketError(error) : undefined}
      onCancel={() => { setError(null); setRemove(null) }} onConfirm={() => remove && void modify(remove, 'remove')} />
    {backup && <MarketDialog title={t('导入预览')} busy={busy === 'import'} onClose={() => { setError(null); setBackup(null) }}>
      <div className={styles.dialogBody}>
        {backup.version != null && <p>{t('版本')}：{backup.version}</p>}
        <strong>{t('变更')}</strong><ul>{backup.changes.map((change, i) => <li key={i}>{change}</li>)}</ul>
        {!!backup.conflicts.length && <div className={styles.caution}><strong>{t('冲突')}</strong>
          <ul>{backup.conflicts.map((conflict, i) => <li key={i}>{conflict}</li>)}</ul></div>}
        {error != null && <MarketProblem error={error} />}
        <footer className={styles.dialogActions}>
          <MarketDismiss disabled={!!busy}>{t('取消')}</MarketDismiss>
          <button type="button" className={styles.primaryButton} disabled={!!busy || !!backup.conflicts.length}
            onClick={() => void run('import', async () => {
              await api.importBackup(user, backup.preview_id); setBackup(null); setNotice('配置已导入。'); refresh()
            })}>{t('确认导入')}</button>
        </footer>
      </div>
    </MarketDialog>}
  </section>
}
