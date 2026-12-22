import { useEffect, useId, useMemo, useRef, useState, type RefObject } from 'react'
import { KemoIcon } from '../components/KemoIcon'
import { ExitFrame } from '../components/ExitFrame'
import { spring, useSpringMenu } from '../components/SpringMenu'
import { t, useLanguage } from '../i18n'
import { searchSettings, type SearchScope, type SettingHit } from './settingsSearchIndex'
import type { SettingsTab } from './settingsSupport'
import styles from './SettingsSearch.module.css'

type Props = SearchScope & {
  tab: SettingsTab
  onNavigate: (tab: SettingsTab) => void
  contentRef: RefObject<HTMLDivElement | null>
}

function findTarget(root: HTMLElement, hit: SettingHit) {
  if (hit.title === hit.category) return root.firstElementChild
  const headings = root.querySelectorAll('.setting-section-head > :first-child, .settings-restart-copy > strong')
  const heading = Array.from(headings).find(node => node.textContent === t(hit.section || hit.title))
  if (!hit.section) return heading?.closest('.setting-section-head, .settings-restart-card')
  const section = heading?.closest('.setting-section')
  if (!section) return null
  // Only compare label text, excluding scope badges, current values and descriptions.
  const labels = section.querySelectorAll('.setting-copy > strong, .settings-info-row > strong, .background-enable-row strong, .background-range > span, label > span:first-child')
  const label = Array.from(labels).find(node => node.firstChild?.textContent === t(hit.title))
  return label?.closest('.setting-row, .background-enable-row, label') || heading
}

export function SettingsSearch({ tab, onNavigate, contentRef, windows, provider, compression }: Props) {
  const language = useLanguage()
  const id = useId()
  const input = useRef<HTMLInputElement>(null)
  const list = useRef<HTMLDivElement>(null)
  const [query, setQuery] = useState('')
  const [open, setOpen] = useState(false)
  const [index, setIndex] = useState(0)
  const [target, setTarget] = useState<SettingHit>()
  const results = useMemo(() => searchSettings(query, { windows, provider, compression }),
    [query, windows, provider, compression, language])
  const visible = open && Boolean(query.trim())
  const popup = useSpringMenu(visible, 'top')
  const active = index < results.length ? index : 0

  useEffect(() => {
    if (visible) list.current?.children[active]?.scrollIntoView?.({ block: 'nearest' })
  }, [active, visible, results])

  useEffect(() => {
    const root = contentRef.current
    if (!root || !target) return
    if (target.tab !== tab) {
      setTarget(undefined)
      return
    }
    // A search from a read-only tab may precede the first configuration response.
    let current: HTMLElement | null = null
    const reveal = () => {
      const element = findTarget(root, target)
      if (!(element instanceof HTMLElement) || element.classList.contains('settings-loading')) return
      observer.disconnect()
      current = element
      element.scrollIntoView?.({ block: 'center' })
      element.tabIndex = -1
      element.focus({ preventScroll: true })
      element.classList.add(styles.located)
      clearTimeout(timer)
      timer = window.setTimeout(() => setTarget(undefined), 2200)
    }
    const observer = new MutationObserver(reveal)
    let timer = window.setTimeout(() => setTarget(undefined), 12000)
    observer.observe(root, { childList: true, subtree: true })
    reveal()
    return () => {
      observer.disconnect()
      clearTimeout(timer)
      current?.classList.remove(styles.located)
      current?.removeAttribute('tabindex')
    }
  }, [target, tab, contentRef])

  function choose(hit: SettingHit) {
    setOpen(false)
    setQuery('')
    setIndex(0)
    input.current?.blur()
    onNavigate(hit.tab)
    setTarget(hit)
  }

  return <div className={styles.search} onBlur={event => {
    if (!event.currentTarget.contains(event.relatedTarget)) setOpen(false)
  }}>
    <KemoIcon name="search" size={16} />
    <input ref={input} className="input" role="combobox" aria-label={t('搜索全部配置')}
      aria-autocomplete="list" autoComplete="off" aria-expanded={visible}
      aria-controls={visible ? id : undefined} aria-activedescendant={visible && results.length ? id + active : undefined}
      placeholder={t('搜索全部配置')} value={query} onFocus={() => setOpen(true)}
      onClick={() => setOpen(true)}
      onChange={event => { setQuery(event.target.value); setIndex(0); setOpen(true) }}
      onKeyDown={event => {
        if (event.nativeEvent.isComposing) return
        if (event.key === 'Escape' && query) {
          event.preventDefault()
          event.stopPropagation()
          setQuery(''); setIndex(0); setOpen(false)
        } else if (results.length && (event.key === 'ArrowDown' || event.key === 'ArrowUp')) {
          event.preventDefault()
          setOpen(true)
          setIndex((active + (event.key === 'ArrowDown' ? 1 : -1) + results.length) % results.length)
        } else if (visible && event.key === 'Enter' && results[active]) {
          event.preventDefault()
          choose(results[active])
        }
      }} />
    {query && <button type="button" className={styles.clear} aria-label={t('清除搜索')}
      onMouseDown={event => event.preventDefault()}
      onClick={() => { setQuery(''); setIndex(0); input.current?.focus() }}><KemoIcon name="close" size={14} /></button>}
    {popup && <div {...popup} className={styles.popup + ' ' + spring.pop}>
      <ExitFrame exiting={!visible}>
        <div id={id} ref={list} role="listbox" aria-label={t('搜索全部配置')}>
          {results.map((hit, i) => <div key={hit.tab + ':' + hit.section + ':' + hit.title}
            role="option" id={id + i} aria-selected={active === i} className={styles.option}
            onMouseDown={event => event.preventDefault()} onClick={() => choose(hit)}>
            <span>{t(hit.title)}</span>
            {hit.title !== hit.category && <small>{[hit.category, hit.section].filter(Boolean).map(label => t(label)).join(' › ')}</small>}
          </div>)}
        </div>
        {!results.length && <div className={styles.empty} role="status">{t('没有匹配的配置项')}</div>}
      </ExitFrame>
    </div>}
  </div>
}
