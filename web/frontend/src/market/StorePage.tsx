import { useEffect, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { NavLink, Navigate, useLocation, useOutletContext, useParams } from 'react-router-dom'
import type { ShellOutletContext } from '../components/appShellTypes'
import { t, useLanguage } from '../i18n'
import { InfoPortrait, InfoRow, InfoSection, ProjectLink } from '../pages/SettingsInfo'
import { github, repository } from '../pages/siteMeta'
import { KemoIcon } from '../reference/ReferenceIcon'
import { openWorkspaceStoreTasks } from '../store/workspace'
import { copyText } from '../utils/clipboard'
import { Advanced } from './Advanced'
import { CatalogPages } from './CatalogPages'
import { InstallDialog } from './InstallDialog'
import { Installed } from './Installed'
import { marketKey, type Preview } from './api'
import { DownloadAction, MarketEmpty, marketPath } from './shared'
import styles from './market.module.css'

const tabs = [
  { id: 'discover', title: '发现', icon: 'compass' },
  { id: 'favorites', title: '收藏', icon: 'heart' },
  { id: 'installed', title: '已安装', icon: 'packageCheck' },
  { id: 'advanced', title: '高级', icon: 'sliders' },
  { id: 'about', title: '关于', icon: 'info' },
] as const

const community = github + '/kemo-index-market'
const authorGuide = community + '/blob/main/docs/author-guide.md'
const repositoryExample = 'https://github.com/OWNER/REPO'
const marketMark = '/market/kemo-index-market.ico'

function About() {
  const [copyStatus, setCopyStatus] = useState('')
  useEffect(() => {
    const link = document.querySelector<HTMLLinkElement>('link[rel="icon"]')
    if (!link) return
    const previous = link.href
    link.href = marketMark
    return () => { link.href = previous }
  }, [])
  const copyRepository = async () => {
    try { await copyText(repositoryExample); setCopyStatus('已复制') }
    catch { setCopyStatus('复制失败') }
  }
  return <section className="settings-content" aria-label={t('关于能力市场')}>
    <InfoSection title="关于能力市场">
      <div className="settings-info-body">
        <InfoPortrait src={marketMark} alt="Kemo Index Market" />
        <p><strong>Kemo Index Market</strong></p>
        <p>{t('作者在自己的仓库发布能力包，社区审核收录，安装在 Kemo 内完成。')}</p>
        <p className="settings-info-secondary">{t('自动校验不等于安全认证，权限声明不等于沙箱隔离。请只安装审查过且信任的能力包。')}</p>
      </div>
    </InfoSection>
    <InfoSection title="项目入口">
      <InfoRow label="主框架与运行时"><ProjectLink href={repository}>Kemo Agent</ProjectLink></InfoRow>
      <InfoRow label="能力包发布与分发"><ProjectLink href={github + '/kemo-plugin-market'}>Kemo Plugin Market</ProjectLink></InfoRow>
      <InfoRow label="社区索引、校验与收录"><ProjectLink href={community}>Kemo Index Market</ProjectLink></InfoRow>
      <InfoRow label="索引、包格式与安装合同">
        <ProjectLink href={repository + '/blob/kemo-preview/knowledge/global/web/capability-market.md'}>
          {t('能力市场文档')}
        </ProjectLink>
      </InfoRow>
    </InfoSection>
    <InfoSection title="发布自己的能力包">
      <section className={styles.publishPath}>
        <div className={styles.publishHeading}>
          <h3>{t('自建仓库')}</h3>
          <div className={styles.inlineActions}>
            <DownloadAction url="/market/kemo-index-template.json">{t('下载索引模板')}</DownloadAction>
            <DownloadAction url="/market/kemo-market-template.zip">{t('下载模板')}</DownloadAction>
            <ProjectLink href={authorGuide}>{t('作者指南')}</ProjectLink>
          </div>
        </div>
        <p>{t('在公开 GitHub 仓库默认分支根目录放置 kemo-index.json，填写 ZIP 的实际地址和 SHA-256。')}</p>
        <pre className={styles.code}><code>Get-FileHash -Algorithm SHA256 .\package.zip</code></pre>
        <p>{t('替换模板中的占位符，再到「高级 → 索引源」添加仓库。')}</p>
        <div className={styles.inlineActions}>
          <code>{repositoryExample}</code>
          <button type="button" className={styles.iconButton} title={t('复制仓库地址格式')}
            aria-label={t('复制仓库地址格式')} onClick={() => void copyRepository()}>
            <KemoIcon name="copy" />
          </button>
          {copyStatus && <small role={copyStatus === '复制失败' ? 'alert' : 'status'}>{t(copyStatus)}</small>}
        </div>
      </section>
      <section className={styles.publishPath}>
        <div className={styles.publishHeading}>
          <h3>{t('提交社区市场')}</h3>
          <div className={styles.inlineActions}>
            <ProjectLink href={community + '/issues/new?template=plugin-add.yml'}>{t('提交收录申请')}</ProjectLink>
            <ProjectLink href={authorGuide + '#2-提交收录'}>{t('作者指南')}</ProjectLink>
            <ProjectLink href={community + '/blob/main/docs/maintainer-checklist.md'}>{t('收录标准')}</ProjectLink>
          </div>
        </div>
        <p>{t('用同一份索引提交收录申请，校验后由维护者审核。社区索引不托管 ZIP。')}</p>
      </section>
    </InfoSection>
    <InfoSection title="开源许可">
      <InfoRow label="许可证"><ProjectLink href={community + '/blob/main/LICENSE'}>LICENSE</ProjectLink></InfoRow>
      <InfoRow label="安全政策"><ProjectLink href={community + '/blob/main/SECURITY.md'}>SECURITY.md</ProjectLink></InfoRow>
      <InfoRow label="行为准则"><ProjectLink href={community + '/blob/main/CODE_OF_CONDUCT.md'}>CODE_OF_CONDUCT.md</ProjectLink></InfoRow>
    </InfoSection>
  </section>
}

export function StorePage() {
  useLanguage()
  const { section } = useParams()
  const location = useLocation()
  const ctx = useOutletContext<ShellOutletContext>()
  const tab = tabs.find(item => item.id === section)
  if (!tab) return <Navigate to={{
    pathname: '/store/discover', search: location.search, hash: location.hash,
  }} replace />
  return <StoreContent key={ctx.user} context={ctx} tab={tab.id} search={location.search} />
}

function StoreContent({ context, tab, search }: {
  context: ShellOutletContext; tab: typeof tabs[number]['id']; search: string
}) {
  const { user, sessionId, chatRunning } = context
  const client = useQueryClient()
  const [preview, setPreview] = useState<Preview | null>(null)
  const [queued, setQueued] = useState(false)
  return <div className={styles.market} data-capability-market>
    <header className={styles.pageHeading}>
      <h1>{t('能力市场')}</h1>
      <p>{t('发现、收藏和管理适合你的 Kemo 能力。')}</p>
    </header>
    <div className={styles.layout}>
      <nav className={styles.nav} aria-label={t('能力市场')}>
        {tabs.map(({ id, title, icon }) => <NavLink key={id} to={marketPath(id, search)} end>
          <KemoIcon name={icon} size={17} /><span>{t(title)}</span>
        </NavLink>)}
      </nav>
      <div className={styles.content}>
        {queued && <div className={styles.notice} role="status">
          <KemoIcon name="packageCheck" size={17} /><span>{t('已加入安装队列，可查看实时进度。')}</span>
          <button type="button" onClick={() => openWorkspaceStoreTasks(user)}>{t('查看任务')}</button>
          <button type="button" onClick={() => setQueued(false)}>{t('关闭')}</button>
        </div>}
        {!user && tab !== 'about' ? <MarketEmpty title={t('未选择用户')} />
          : tab === 'discover' || tab === 'favorites' ? <CatalogPages key={tab} user={user} search={search} section={tab}
            onPreview={value => { setQueued(false); setPreview(value) }} />
            : tab === 'installed' ? <Installed user={user} sessionId={sessionId} chatRunning={chatRunning} search={search} onPreview={setPreview} />
              : tab === 'advanced' ? <Advanced user={user} /> : <About />}
      </div>
    </div>
    {preview && <InstallDialog key={preview.preview_id} user={user} preview={preview} onClose={() => setPreview(null)}
      onQueued={() => { setPreview(null); setQueued(true); void client.invalidateQueries({ queryKey: marketKey(user) }) }} />}
  </div>
}
