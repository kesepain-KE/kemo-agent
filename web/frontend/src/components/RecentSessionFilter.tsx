import { useEffect } from 'react'
import { createPortal } from 'react-dom'
import { Clock, ListFilter, MessagesSquare, Pin, Search, Star, Tag } from 'lucide-react'
import { useHistoryTags } from '../hooks/useHistoryTags'
import { ChoiceMark, Match, moveChoice, spring, useChoice } from './SpringMenu'
import { t } from '../i18n'
import styles from './RecentSessionFilter.module.css'

export interface RecentFilter {
  recentFirst?: boolean
  pinned: boolean
  favorite: boolean
  tagId?: number
}

interface Props {
  user: string
  inactive: boolean
  value: RecentFilter
  onChange: (next: RecentFilter) => void
}

export function RecentSessionFilter({ user, inactive, value, onChange }: Props) {
  const { attributes, id, open, panel, popup, position, toggle } = useChoice<HTMLButtonElement>(inactive,
    { minWidth: 212, maxHeight: 332, align: 'outside-right' })
  const { tags, rows: options, searchable, search, setSearch, pending } = useHistoryTags(user, open)
  const count = [value.recentFirst, value.favorite, value.pinned, value.tagId].filter(Boolean).length

  useEffect(() => {
    if (!open) return
    panel.current?.querySelector('button')?.focus({ preventScroll: true })
    panel.current?.querySelector('[role="group"] [aria-pressed="true"]')?.scrollIntoView?.({ block: 'nearest' })
  }, [open, panel])

  return <div className={`section-label ${styles.heading}`}>
    {t('最近对话')}
    <button {...attributes} className={styles.trigger + ' ' + spring.trigger} type="button" data-active={count > 0}
      aria-haspopup="dialog" onClick={toggle}
      onKeyDown={event => {
        if (!open && event.key === 'ArrowDown') { event.preventDefault(); toggle() }
      }}>
      <ListFilter size={14} />{t('筛选')}{count > 0 && <b aria-hidden="true">{count}</b>}
    </button>
    {popup && createPortal(<div {...popup} className={styles.panel + ' ' + spring.pop} style={position}
      data-filtered={!!search || undefined}
      onKeyDown={event => {
        if (event.key === 'Tab') {
          const options = event.currentTarget.querySelectorAll<HTMLElement>('button:enabled, input:enabled')
          const first = options[0], last = options[options.length - 1]
          if (event.target === (event.shiftKey ? first : last)) {
            event.preventDefault()
            const target = event.shiftKey ? last : first
            target?.focus()
          }
          return
        }
        moveChoice(event, panel.current, event.target instanceof HTMLInputElement ? '[role="group"] button' : 'button')
      }}
      id={id} role="dialog" aria-modal="false" aria-label={t('筛选')}>
      <button type="button" data-choice-row aria-pressed={!count} onClick={() => onChange({ favorite: false, pinned: false })}>
        <MessagesSquare />{t('全部')}<ChoiceMark />
      </button>
      <button type="button" data-choice-row aria-pressed={!!value.recentFirst}
        onClick={() => onChange({ ...value, recentFirst: !value.recentFirst })}>
        <Clock />{t('最近')}<ChoiceMark />
      </button>
      <button type="button" data-choice-row aria-pressed={value.favorite} onClick={() => onChange({ ...value, favorite: !value.favorite })}>
        <Star />{t('已收藏')}<ChoiceMark />
      </button>
      <button type="button" data-choice-row aria-pressed={value.pinned} onClick={() => onChange({ ...value, pinned: !value.pinned })}>
        <Pin />{t('已置顶')}<ChoiceMark />
      </button>
      <div className={styles.caption}>
        {searchable && <label className={spring.search}>
          <Search size={14} aria-hidden="true" />
          <input aria-label={t('搜索标签')} placeholder={t('搜索标签…')} maxLength={160} autoComplete="off"
            value={search} onChange={event => setSearch(event.target.value)} />
        </label>}
      </div>
      <div data-choice-scroll role="group" aria-label={t('标签')} className={styles.tags}>
        {options.map(tag => {
          const active = value.tagId === tag.id
          return <button type="button" data-choice-row key={tag.id} aria-label={tag.name} aria-pressed={active}
            onClick={() => onChange({ ...value, tagId: active ? undefined : tag.id })}>
            <Tag /><span title={tag.name}><Match label={tag.name} query={search} /></span><ChoiceMark />
          </button>
        })}
        {tags.isLoading || (pending && !options.length) ? <span role="status">{t('加载中…')}</span>
          : tags.isError ? <button onClick={() => void (tags.isFetchNextPageError
            ? tags.fetchNextPage() : tags.refetch())}>{t('重试')}</button>
          : !options.length ? <span role="status">{t(search.trim() ? '没有匹配的标签' : '还没有标签')}</span>
          : tags.hasNextPage && <button disabled={tags.isFetching}
            onClick={() => void tags.fetchNextPage()}>{tags.isFetchingNextPage ? t('加载中…') : t('加载更多')}</button>}
      </div>
    </div>, document.body)}
  </div>
}
