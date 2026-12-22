import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent, type RefObject } from 'react'
import { createPortal } from 'react-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  createHistoryTag, deleteHistoryTag, getSessionTags,
  renameHistoryTag, setSessionTagAssignment, type ArchiveTag,
} from '../api/historyTags'
import { useHistoryTags } from '../hooks/useHistoryTags'
import { t } from '../i18n'
import { KemoIcon } from './KemoIcon'
import type { SessionsResponse } from '../types/api'
import { GlobalConfirmDialog } from './GlobalConfirmDialog'
import { ChoiceMark, Match, moveChoice, spring } from './SpringMenu'
import styles from './HistoryTagPicker.module.css'

export type HistoryTagAnchor = { rect: DOMRect; trigger: HTMLElement | null }
export type HistoryTagTarget = HistoryTagAnchor & { archive?: { source: string; session_id: string } }

interface Props {
  panel: RefObject<HTMLElement | null>
  visible: boolean
  user: string
  target: HistoryTagTarget
  selectedTag: ArchiveTag | null
  backdrop: HTMLButtonElement | null
  onSelect: (tag: ArchiveTag) => void
  onRename: (tag: ArchiveTag) => void
  onDelete: (tagId: number) => void
  onClose: (restoreFocus?: boolean, preferFilterFocus?: boolean) => void
}

type Intent = { id: number; selected: boolean }
type FailedIntent = Intent & { message: string }
const message = (error: unknown) => error instanceof Error ? error.message : t('操作失败，请重试')

export function HistoryTagPicker({ panel, visible, user, target, selectedTag, backdrop, onSelect, onRename, onDelete, onClose }: Props) {
  const client = useQueryClient()
  const [draft, setDraft] = useState<{ tag?: ArchiveTag; name: string } | null>(null)
  const [deleting, setDeleting] = useState<ArchiveTag | null>(null)
  const [managementError, setManagementError] = useState('')
  const [intents, setIntents] = useState<Intent[]>([])
  const [failures, setFailures] = useState<FailedIntent[]>([])
  const [position, setPosition] = useState({ left: 12, top: 12 })
  const searchInput = useRef<HTMLInputElement>(null)
  const draftInput = useRef<HTMLInputElement>(null)
  const pending = useRef(new Set<number>())
  const open = useRef(false)
  const refreshOnClose = useRef(false)
  const archiveKey = ['history-session-tags', user, target.archive?.source, target.archive?.session_id]
  const tagsKey = ['history-tags', user]

  const { tags, rows, searchable, search, setSearch, pending: filtering } = useHistoryTags(user, visible)
  const archive = useQuery({
    queryKey: archiveKey,
    queryFn: ({ signal }) => getSessionTags(user, target.archive!, signal),
    enabled: Boolean(target.archive),
    retry: false,
  })
  const refreshTags = () => { void client.invalidateQueries({ queryKey: tagsKey }) }
  const assignment = useMutation({
    scope: { id: JSON.stringify(archiveKey) },
    mutationFn: ({ record, intent }: { record: NonNullable<typeof archive.data>; intent: Intent }) =>
      setSessionTagAssignment(user, record, intent.id, intent.selected),
    onSuccess: async result => {
      await client.cancelQueries({ queryKey: archiveKey, exact: true })
      client.setQueryData(archiveKey, result)
      if (open.current) refreshOnClose.current = true
      else void client.invalidateQueries({ queryKey: ['history-sessions', user] })
      refreshTags()
    },
  })
  const saveTag = useMutation({
    mutationFn: (value: NonNullable<typeof draft>) => value.tag
      ? renameHistoryTag(user, value.tag.id, value.name) : createHistoryTag(user, value.name),
  })
  const removeTag = useMutation({
    mutationFn: (tagId: number) => deleteHistoryTag(user, tagId),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['history-sessions', user] })
      void client.invalidateQueries({ queryKey: ['history-session-tags', user] })
    },
  })

  useEffect(() => {
    if (!visible) return
    open.current = true
    return () => {
      open.current = false
      if (refreshOnClose.current) void client.invalidateQueries({ queryKey: ['history-sessions', user] })
    }
  }, [client, user, visible])
  const editorOpen = draft !== null
  const loading = tags.isLoading || archive.isLoading
  useLayoutEffect(() => {
    if (!visible || editorOpen || loading) return
    const element = panel.current
    if (!element || element.contains(document.activeElement)) return
    const focus = searchInput.current ?? element.querySelector<HTMLButtonElement>('[data-tag-option]:enabled')
      ?? element.querySelector('button')
    focus?.focus({ preventScroll: true })
  }, [visible, editorOpen, loading, searchable, panel])
  const editingTagId = draft?.tag?.id
  useEffect(() => {
    if (editorOpen) draftInput.current?.focus({ preventScroll: true })
  }, [editingTagId, editorOpen])

  useLayoutEffect(() => {
    const element = panel.current
    if (!element) return
    let unfilteredHeight = 0
    const update = () => {
      const { innerWidth, innerHeight } = window
      const { offsetWidth: width, offsetHeight: height } = element
      if (!element.hasAttribute('data-filtered')) unfilteredHeight = height
      const needed = Math.max(unfilteredHeight, height)
      const rect = target.archive ? target.rect : target.trigger?.getBoundingClientRect() ?? target.rect
      const gap = 8
      const margin = 12
      const right = rect.right + gap
      const left = rect.left - gap - width
      const beside = Boolean(target.archive) && (right + width <= innerWidth - margin || left >= margin)
      const below = rect.bottom + gap
      const above = rect.top - gap - height
      const x = beside ? right + width <= innerWidth - margin ? right : left : rect.left
      const upward = below + needed > innerHeight - margin && rect.top - gap - needed >= margin
      const y = beside ? rect.top : upward ? above : below
      const next = {
        left: Math.max(margin, Math.min(x, innerWidth - width - margin)),
        top: Math.max(margin, Math.min(y, innerHeight - height - margin)),
      }
      setPosition(current => current.left === next.left && current.top === next.top ? current : next)
    }
    update()
    const observer = typeof ResizeObserver === 'undefined' ? undefined : new ResizeObserver(update)
    observer?.observe(element)
    window.addEventListener('resize', update)
    return () => { observer?.disconnect(); window.removeEventListener('resize', update) }
  }, [target, panel])

  const selected = new Set(archive.data?.tags.map(item => item.id))
  for (const intent of intents) {
    if (intent.selected) selected.add(intent.id)
    else selected.delete(intent.id)
  }
  const losesAnchor = Boolean(target.archive && selectedTag && archive.data && !selected.has(selectedTag.id))
  useEffect(() => {
    if (!visible || deleting) return
    const dismiss = (event: PointerEvent) => {
      const element = event.target as Node
      if (element !== backdrop && !panel.current?.contains(element) && !target.trigger?.contains(element)) onClose(false)
    }
    const escape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== 'Escape') return
      event.preventDefault()
      event.stopImmediatePropagation()
      onClose(true, losesAnchor)
    }
    document.addEventListener('pointerdown', dismiss)
    document.addEventListener('keydown', escape, true)
    return () => {
      document.removeEventListener('pointerdown', dismiss)
      document.removeEventListener('keydown', escape, true)
    }
  }, [backdrop, deleting, losesAnchor, onClose, target, visible, panel])

  const toggle = async (intent: Intent, record = archive.data) => {
    if (!record || pending.current.has(intent.id)) return
    pending.current.add(intent.id)
    setIntents(items => [...items, intent])
    setFailures(items => items.filter(item => item.id !== intent.id))
    try {
      await assignment.mutateAsync({ record, intent })
    } catch (error) {
      setFailures(items => [...items, { ...intent, message: message(error) }])
    } finally {
      pending.current.delete(intent.id)
      setIntents(items => items.filter(item => item.id !== intent.id))
    }
  }
  const retryAssignment = async (intent: Intent) => {
    const fresh = await archive.refetch()
    if (fresh.isSuccess) await toggle(intent, fresh.data)
  }
  const save = async () => {
    if (!draft?.name.trim() || saveTag.isPending) return
    setManagementError('')
    try {
      const tag = await saveTag.mutateAsync(draft)
      refreshTags()
      setDraft(null)
      if (draft.tag) {
        client.setQueriesData<SessionsResponse>({ queryKey: ['history-sessions', user] }, page =>
          page?.tag_id === tag.id ? { ...page, tag_name: tag.name } : page)
        if (open.current) onRename(tag)
      } else if (target.archive) {
        if (open.current) setSearch('')
        // Finish the explicit create-and-assign even if the popup was closed while saving.
        await toggle({ id: tag.id, selected: true })
      } else if (open.current) {
        onSelect(tag)
      }
    } catch (error) {
      setManagementError(message(error))
    }
  }
  const confirmDelete = async () => {
    if (!deleting || removeTag.isPending) return
    setManagementError('')
    try {
      await removeTag.mutateAsync(deleting.id)
      if (open.current) onDelete(deleting.id)
      refreshTags()
      setDeleting(null)
    } catch (error) {
      setManagementError(message(error))
    }
  }
  const navigateOptions = (event: KeyboardEvent) => {
    if (event.target instanceof HTMLInputElement && event.target !== searchInput.current) return
    moveChoice(event, panel.current, 'button[data-tag-option]')
  }
  const failure = (item: FailedIntent) => (
    <div key={item.id} className={styles.error} role="alert">
      {item.message} <button type="button" onClick={() => void retryAssignment(item)}>{t('重试')}</button>
    </div>
  )

  return <>
    {createPortal(
      <section ref={panel} inert={!visible} aria-hidden={!visible} data-filtered={!!search || undefined}
        data-edge={position.top < target.rect.top ? 'bottom' : 'top'} role="dialog" aria-label={target.archive ? t('给对话打标签') : t('按标签筛选')}
        className={styles.panel + ' ' + spring.pop} style={position} onKeyDown={navigateOptions}>
        <header className={styles.heading}>
          <strong>{t(target.archive ? '给对话打标签' : '按标签筛选')}</strong>
          {target.archive && <small aria-live="polite">{t('已选 {count} 项', { count: selected.size })}</small>}
          <button type="button" aria-label={t('关闭标签面板')} onClick={() => onClose(true, losesAnchor)}><KemoIcon name="close" /></button>
        </header>
        {searchable && <label className={styles.search}>
          <KemoIcon name="search" size={15} />
          <input ref={searchInput} value={search} aria-label={t('搜索标签')} placeholder={t('搜索标签…')}
            maxLength={160} onChange={event => setSearch(event.target.value)} />
        </label>}
        <div data-choice-scroll className={styles.rows}>
          {archive.isError ? <div className={styles.error} role="alert">{message(archive.error)}
            <button type="button" onClick={() => void archive.refetch()}>{t('重试')}</button></div>
            : (archive.isLoading || tags.isLoading || (filtering && !rows.length)) ? <p className={styles.notice}>{t('正在加载…')}</p>
            : tags.isError && !rows.length ? <div className={styles.error} role="alert">{message(tags.error)}
              <button type="button" onClick={() => void tags.refetch()}>{t('重试')}</button></div>
            : rows.length === 0 && <p className={styles.notice}>{t(search.trim() ? '没有匹配的标签' : '还没有标签')}</p>}
          {!archive.isError && rows.map(item => {
            const saving = intents.some(intent => intent.id === item.id)
            const pressed = target.archive ? selected.has(item.id) : selectedTag?.id === item.id
            const error = failures.find(intent => intent.id === item.id)
            return <div data-choice-row className={styles.item} key={item.id}>
              <div className={styles.row}>
                <button type="button" className={styles.option} data-tag-option
                  aria-label={`${item.name} ${item.archive_count}`} aria-pressed={pressed} aria-busy={saving || undefined}
                  disabled={saving || Boolean(target.archive && !archive.data)}
                  onClick={() => target.archive ? void toggle({ id: item.id, selected: !pressed }) : onSelect(item)}>
                  <span className={styles.indicator}>
                    {saving ? <KemoIcon name="spinner" className={styles.spinner} /> : <ChoiceMark />}
                  </span>
                  <span className={styles.name} title={item.name}><Match label={item.name} query={search} /></span>
                  <small title={t('该标签的全部历史对话数')}>{item.archive_count}</small>
                </button>
                {!target.archive && <>
                  <button type="button" aria-label={`${t('重命名标签')} · ${item.name}`}
                    onClick={() => { setManagementError(''); setDraft({ tag: item, name: item.name }) }}><KemoIcon name="edit" size={14} /></button>
                  <button type="button" aria-label={`${t('删除标签')} · ${item.name}`}
                    onClick={() => { setManagementError(''); setDeleting(item) }}><KemoIcon name="trash" size={14} /></button>
                </>}
              </div>
              {error && failure(error)}
            </div>
          })}
          {failures.filter(item => !rows.some(row => row.id === item.id)).map(failure)}
          {tags.hasNextPage && <button type="button" className={styles.more} disabled={tags.isFetchingNextPage}
            onClick={() => void tags.fetchNextPage()}>{t(tags.isFetchNextPageError ? '重试' : '加载更多')}</button>}
        </div>
        <footer className={styles.footer}>
          {draft ? <form onSubmit={event => { event.preventDefault(); void save() }}>
            <input ref={draftInput} value={draft.name} aria-label={t('标签名称')} placeholder={t('标签名称')}
              maxLength={400} onChange={event => setDraft({ ...draft, name: event.target.value })} />
            <button type="submit" disabled={saveTag.isPending || !draft.name.trim()}>
              {t(draft.tag ? '保存' : '创建')}
            </button>
            <button type="button" disabled={saveTag.isPending} aria-label={t('取消')}
              onClick={() => { setDraft(null); setManagementError(''); searchInput.current?.focus() }}><KemoIcon name="close" size={14} /></button>
          </form> : <button type="button" className={styles.add} disabled={Boolean(target.archive && !archive.data)}
            onClick={() => { setManagementError(''); setDraft({ name: '' }) }}>
            <KemoIcon name="plus" size={15} />{t('新建标签')}
          </button>}
          {managementError && !deleting && <div className={styles.error} role="alert">{managementError}</div>}
        </footer>
      </section>, document.body,
    )}
    <GlobalConfirmDialog open={Boolean(deleting)} title={t('确认删除标签？')} detail={deleting?.name}
      description={t('只解除该标签与所有历史归档的关联，不删除任何历史对话。')}
      icon={<KemoIcon name="trash" size={20} />} tone="danger" confirmLabel={t('确认删除')}
      pending={removeTag.isPending} pendingLabel={t('正在删除…')} error={managementError}
      onConfirm={() => void confirmDelete()} onCancel={() => { setDeleting(null); setManagementError('') }} />
  </>
}
