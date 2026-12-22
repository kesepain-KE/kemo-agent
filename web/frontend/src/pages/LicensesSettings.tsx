import { SpringSelect } from '../components/SpringSelect'
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { z } from 'zod'
import { t as tr, useLanguage } from '../i18n'
import { KemoIcon } from '../components/KemoIcon'
import { InfoSection, ProjectLink } from './SettingsInfo'
import { repository } from './siteMeta'

const licenseRoot = import.meta.env.BASE_URL + 'licenses/'
const sourceSchema = z.enum(['npm', 'python', 'vendored'])
const textFile = z.string().regex(/^texts\/[a-z0-9][a-z0-9-]*\.txt$/)
const manifestSchema = z.object({
  schema_version: z.literal(1),
  project_version: z.string(),
  generated_at: z.string(),
  counts: z.object({
    total: z.number().int().nonnegative(),
    npm: z.number().int().nonnegative(),
    python: z.number().int().nonnegative(),
    vendored: z.number().int().nonnegative(),
    pending_review: z.number().int().nonnegative(),
  }),
  python_environment: z.object({ version: z.string(), platform: z.string() }),
})
const componentSchema = z.object({
  id: z.string(),
  name: z.string(),
  version: z.string(),
  license: z.string().nullable(),
  license_expression_raw: z.string().nullable(),
  license_choice: z.string().nullable(),
  source: sourceSchema,
  repository: z.string().nullable(),
  homepage: z.string().nullable(),
  authors: z.array(z.string()),
  description: z.string().nullable(),
  modified: z.boolean(),
  bundled_paths: z.array(z.string()),
  license_text_file: textFile.nullable(),
  notice_text_file: textFile.nullable(),
  evidence_urls: z.array(z.string().url()).optional(),
  review_status: z.enum(['verified', 'pending']),
  review_reason: z.string().nullable(),
})

type Component = z.infer<typeof componentSchema>
const sourceLabels = { npm: 'npm', python: 'Python', vendored: '随包资产' } as const

async function licenseResponse(file: string, mediaType: string, signal?: AbortSignal) {
  const response = await fetch(licenseRoot + file, { signal })
  if (!response.ok || !response.headers.get('content-type')?.startsWith(mediaType)) {
    throw new Error('License asset unavailable')
  }
  return response
}

async function readInventory(signal: AbortSignal) {
  const [manifest, index] = await Promise.all([
    licenseResponse('manifest.json', 'application/json', signal).then(response => response.json()),
    licenseResponse('components.json', 'application/json', signal).then(response => response.json()),
  ])
  const { components } = z.object({ schema_version: z.literal(1), components: z.array(componentSchema) }).parse(index)
  const data = manifestSchema.parse(manifest)
  if (data.counts.total !== components.length) throw new Error('License inventory count mismatch')
  return { manifest: data, components }
}

function LicenseText({ file, title }: { file: string; title: string }) {
  const { data, isError, isPending } = useQuery({
    queryKey: ['license-text', file],
    queryFn: ({ signal }) => licenseResponse(file, 'text/plain', signal).then(response => response.text()),
    staleTime: Infinity,
    retry: false,
  })
  if (isPending) return <p role="status">{tr('正在读取许可正文…')}</p>
  if (isError) return <p role="alert">{tr('无法读取 {name} 的许可资料。', { name: title })}</p>
  return <pre className="license-text" tabIndex={0} aria-label={title}>{data}</pre>
}

function LicenseEntry({ component }: { component: Component }) {
  const [open, setOpen] = useState(false)
  const { name, version, license, source, review_status } = component
  const upstream = component.repository ?? component.homepage
  const title = name + ' ' + version
  return <details className="license-entry" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>
      <span className="license-name"><strong>{name}</strong><span className="mono">{version}</span></span>
      <span className="badge">{tr(sourceLabels[source])}</span>
      <span className="license-expression">{review_status === 'pending' ? tr('许可待复核') : license}</span>
      <KemoIcon name="chevronDown" size={14} />
    </summary>
    {open ? <div className="license-entry-body">
      {component.description && <p>{component.description}</p>}
      {review_status === 'pending' && <p className="license-review">{tr(component.review_reason ?? '许可待复核')}</p>}
      {upstream?.startsWith('https://') && <ProjectLink href={upstream}>{tr('上游来源')}</ProjectLink>}
      {component.authors.length > 0 && <p>{tr('作者')}：{component.authors.join(' · ')}</p>}
      {component.license_choice && <p>{tr('采用的许可')}：{component.license_choice}</p>}
      <p>{tr('修改状态')}：{tr(component.modified ? '有改动或重新打包' : '未修改')}</p>
      {component.bundled_paths.length > 0 && <ul className="license-paths" aria-label={tr('随包路径')}>
        {component.bundled_paths.map(path => <li key={path}><code>{path}</code></li>)}
      </ul>}
      {component.evidence_urls?.filter(url => url.startsWith('https://')).map(url =>
        <ProjectLink key={url} href={url}>{tr('许可依据')} · {new URL(url).hostname}</ProjectLink>
      )}
      {component.license_text_file && <LicenseText file={component.license_text_file} title={title} />}
      {component.notice_text_file && <LicenseText file={component.notice_text_file} title={title + ' NOTICE'} />}
    </div> : null}
  </details>
}

export function LicensesSettings() {
  const language = useLanguage()
  const [query, setQuery] = useState('')
  const [source, setSource] = useState('')
  const [license, setLicense] = useState('')
  const [projectText, setProjectText] = useState(false)
  const [notices, setNotices] = useState(false)
  const inventory = useQuery({
    queryKey: ['license-inventory'],
    queryFn: ({ signal }) => readInventory(signal),
    staleTime: Infinity,
    retry: false,
  })
  const { manifest, components = [] } = inventory.data ?? {}
  const licenses = [...new Set(components.flatMap(component => component.license ? [component.license] : []))].sort()
  const keyword = query.trim().toLowerCase()
  const visible = components.filter(component =>
    (!source || component.source === source)
    && (!license || component.license === license)
    && (!keyword || [component.name, component.version, component.license, component.license_expression_raw]
      .some(value => value?.toLowerCase().includes(keyword))),
  )

  return <>
    <InfoSection title="项目许可">
      <div className="settings-info-body">
        <p>{tr('kemo-agent 的原创代码基于 Apache License 2.0 发布。')}</p>
        <p>{tr('你可以使用、修改和分发本项目，包括商业用途。分发时请保留许可证及适用的版权和归属声明，注明改过的文件，不要暗示原作者背书。')}</p>
        <p>{tr('第三方代码、原生二进制、字体、图标和资源适用各自的许可证。')}</p>
        {manifest ? <>
          <div className="settings-info-actions">
            <button type="button" className="module-btn" aria-expanded={projectText} aria-controls="project-license-text" onClick={() => setProjectText(!projectText)}>
              <KemoIcon name="chevronDown" size={14} />{tr('查看 Apache-2.0 完整正文')}
            </button>
            <a className="settings-info-link" href={licenseRoot + 'third-party-notices.txt'} download>
              {tr('下载第三方声明')}<KemoIcon name="download" size={14} />
            </a>
          </div>
          <div id="project-license-text">{projectText && <LicenseText file="project-license.txt" title="Apache License 2.0" />}</div>
        </> : <ProjectLink href={repository + '/blob/HEAD/LICENSE'}>{tr('查看仓库 LICENSE')}</ProjectLink>}
      </div>
    </InfoSection>
    {inventory.isPending ? <p className="settings-loading" role="status">{tr('正在读取许可清单…')}</p> : null}
    {inventory.isError ? <div className="settings-notice" role="alert">{tr('许可清单未随此构建提供，或文件无法读取。')}</div> : null}
    {manifest && <>
      <InfoSection title="清单概览">
        <div className="settings-info-body">
          <dl className="license-counts">
            <div><dt>{tr('清单组件总数')}</dt><dd>{manifest.counts.total}</dd></div>
            <div><dt>{tr('随包资产')}</dt><dd>{manifest.counts.vendored}</dd></div>
            <div><dt>{tr('待复核项')}</dt><dd className={manifest.counts.pending_review ? 'license-review' : undefined}>{manifest.counts.pending_review}</dd></div>
          </dl>
          <p className="settings-info-secondary">v{manifest.project_version} · {tr('生成时间')} <time dateTime={manifest.generated_at}>{new Date(manifest.generated_at).toLocaleString(language)}</time></p>
          <p className="settings-info-secondary">{tr('Python 依赖为所列环境的解析快照，不代表其他安装环境的最终版本。')} <code>Python {manifest.python_environment.version} · {manifest.python_environment.platform}</code></p>
          <p>{tr('清单随构建提供，不扫描你的私人文件或额外安装的插件。')}</p>
          {manifest.counts.pending_review > 0 && <p className="license-review" role="status">{tr('仍有许可资料待复核，正式发包检查不会通过。')}</p>}
        </div>
      </InfoSection>
      <InfoSection title="组件清单">
        <div className="settings-info-body">
          <div className="license-toolbar">
            <label><span>{tr('搜索组件')}</span><input className="config-field" type="search" value={query} placeholder={tr('名称、版本、许可证')} onChange={event => setQuery(event.target.value)} /></label>
            <label><span>{tr('组件来源')}</span><SpringSelect className="config-field" value={source} onChange={event => setSource(event.target.value)}>
              <option value="">{tr('全部来源')}</option>
              {sourceSchema.options.map(value => <option key={value} value={value}>{tr(sourceLabels[value])}</option>)}
            </SpringSelect></label>
            <label><span>{tr('许可证筛选')}</span><SpringSelect className="config-field" value={license} onChange={event => setLicense(event.target.value)}>
              <option value="">{tr('全部许可证')}</option>
              {licenses.map(value => <option key={value} value={value}>{value}</option>)}
            </SpringSelect></label>
          </div>
          <p className="settings-info-secondary" role="status">{tr('{count} 个匹配组件', { count: visible.length })}</p>
          {visible.length ? <div className="license-list">{visible.map(component => <LicenseEntry key={component.id} component={component} />)}</div>
            : <div className="settings-notice">{tr('没有匹配的组件。')} <button type="button" className="module-btn" onClick={() => {
              setQuery(''); setSource(''); setLicense('')
            }}>{tr('清除筛选')}</button></div>}
        </div>
      </InfoSection>
      <InfoSection title="随包声明">
        <div className="settings-info-body">
          <details onToggle={event => setNotices(event.currentTarget.open)}>
            <summary>{tr('查看第三方声明')}</summary>
            {notices && <LicenseText file="third-party-notices.txt" title={tr('随包声明')} />}
          </details>
        </div>
      </InfoSection>
    </>}
  </>
}
