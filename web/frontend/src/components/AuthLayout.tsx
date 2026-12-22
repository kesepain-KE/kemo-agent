import { SpringSelect } from './SpringSelect'
import { t as tr, useLanguage } from '../i18n'
import { useLayoutEffect, type ReactNode } from 'react'
import { ShieldCheck } from 'lucide-react'
import { languages, normalizeLanguage } from '../i18n/locales'
import { useUiStore } from '../store/ui'
import styles from '../pages/AuthPage.module.css'

export function AuthLayout({ children }: { children: ReactNode }) {
  const language = useLanguage()
  useLayoutEffect(() => { useUiStore.getState().activateLanguage('') }, [])
  const theme = useUiStore(state => state.theme)
  const fontSize = useUiStore(state => state.fontSize)
  useLayoutEffect(() => {
    document.documentElement.dataset.theme = theme
    document.documentElement.dataset.fontSize = fontSize
    document.documentElement.dataset.fontsize = fontSize === 'small' ? 'compact' : fontSize === 'large' ? 'large' : 'default'
  }, [theme, fontSize])

  return (
    <main className={styles.screen}>
      <section className={styles.panel} aria-label={tr('访问认证')}>
        <header className={styles.brand}>
          <span className={styles.logo}>
            <img src="/kemo-agent.jpg" width={571} height={568} alt="" />
          </span>
          <div className={styles.brandCopy}>
            <strong>kemo-agent</strong>
            <span>Personal Agent Runtime</span>
          </div>
        </header>
        <SpringSelect aria-label={tr('网页语言')} className={styles.language} value={language}
          onChange={event => useUiStore.getState().setLanguage(normalizeLanguage(event.target.value), '')}>
          {languages.map(item => <option key={item.code} value={item.code}>{item.name}</option>)}
        </SpringSelect>
        {children}
        <footer className={styles.footer}>
          <ShieldCheck size={15} aria-hidden="true" />
          <p>{tr('认证信息仅用于登录，不会进入智能体上下文。')}</p>
        </footer>
      </section>
    </main>
  )
}
