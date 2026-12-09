import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { NavLink, Navigate, useLocation, useOutletContext, useParams } from 'react-router-dom'
import type { ShellOutletContext } from '../components/appShellTypes'
import { t, useLanguage } from '../i18n'
import { KemoIcon } from '../reference/ReferenceIcon'
import { openWorkspaceStoreTasks } from '../store/workspace'
import { Advanced } from './Advanced'
import { CatalogPages } from './CatalogPages'
import { InstallDialog } from './InstallDialog'
import { Installed } from './Installed'
import { marketKey, type Preview } from './api'
import { DownloadAction, MarketEmpty, MarketPanel, MarketPanelRow, marketPath } from './shared'
import styles from './market.module.css'

const tabs = [
  { id: 'discover', title: '发现', icon: 'compass' },
  { id: 'favorites', title: '收藏', icon: 'heart' },
  { id: 'installed', title: '已安装', icon: 'packageCheck' },
  { id: 'advanced', title: '高级', icon: 'sliders' },
  { id: 'about', title: '关于', icon: 'info' },
] as const

function About() {
  return <section className={styles.section} aria-label={t('关于')}>
    <div className={styles.sectionHeading}><div><h2>{t('关于能力市场')}</h2><p>{t('从能力包到 Kemo 的日常工作。')}</p></div></div>
    <div className="settings-content">
      <MarketPanel icon="blocks" title={t('Kemo 生态')}>
        <p>{t('Kemo Agent 使用原有运行时加载知识库、技能、子智能体、工具、感知、拓展和消息路由。超级工作流由这些组件组成。')}</p>
        <p>{t('官方和第三方索引分开展示。权限声明用于告知，不代表安全审查或沙箱隔离。')}</p>
      </MarketPanel>
      <MarketPanel icon="knowledge" title={t('发布自己的能力包')}>
        <ol className={styles.steps}>
          <li>{t('填写包清单、版本、兼容范围和权限，按需附加问卷。')}</li>
          <li>{t('将清单和组件打包成 ZIP，计算文件的 SHA-256。')}</li>
          <li>{t('将版本、下载地址和摘要提交给索引维护者，或分享本地 ZIP。')}</li>
        </ol>
        <pre className={styles.code}>Get-FileHash -Algorithm SHA256 .\package.zip</pre>
        <MarketPanelRow control={<DownloadAction url="/market/kemo-market-template.zip">{t('下载模板')}</DownloadAction>}>
          <span>{t('解压模板后，可试装其中的示例 ZIP。')}</span>
        </MarketPanelRow>
      </MarketPanel>
    </div>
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
