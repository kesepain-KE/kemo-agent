import { manualRefresh } from '../reference/shared.js'
import { t as tr, useLanguage } from '../i18n'
import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ChoiceMark, Match, moveChoice, SEARCH_MIN_OPTIONS, spring, useSpringMenu } from './SpringMenu'
import { useIsMutating, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useAnchoredPopover } from '../hooks/useAnchoredPopover'
import { Search } from 'lucide-react'
import { ApiError, getChatProviderModels, getKemoProviderModels } from '../api/client'
import type { ProviderSummary } from '../types/api'
import { providerSaveFilter, saveUserConfig } from '../providerConfigSave'
import { KemoIcon } from './KemoIcon'
import styles from './ComposerModelSelect.module.css'

interface ComposerModelSelectProps {
  user: string
  provider?: ProviderSummary
  disabled?: boolean
}

export function ComposerModelSelect({ user, provider, disabled = false }: ComposerModelSelectProps) {
  useLanguage()
  const client = useQueryClient()
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState('')
  const [pendingModel, setPendingModel] = useState('')
  const forceRefreshRef = useRef(false)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const popoverRef = useRef<HTMLDivElement>(null)
  const searchRef = useRef<HTMLInputElement>(null)
  const listId = useId()
  const position = useAnchoredPopover(open, triggerRef, {
    minWidth: 320, maxHeight: 420, preferAbove: true, align: 'start',
  }, popoverRef)
  const popup = useSpringMenu(open, position.top === 'auto' ? 'bottom' : 'top', popoverRef)
  const protocol = provider?.type
  const available = Boolean(user && provider?.configured && (protocol === 'chat' || protocol === 'kemo'))
  const configSaving = useIsMutating(providerSaveFilter(user)) > 0
  const blocked = disabled || configSaving || Boolean(pendingModel) || !available
  const modelsQuery = useQuery({
    queryKey: ['composer-provider-models', user, protocol, provider?.base_url],
    queryFn: async ({ signal }) => {
      if (protocol === 'kemo') {
        const response = await getKemoProviderModels(user, forceRefreshRef.current, signal)
        return response.data.filter((model) => model.task === 'llm')
          .map((model) => ({ id: model.id, detail: model.provider_id }))
      }
      const response = await getChatProviderModels(user, signal)
      return response.data.map((model) => ({ id: model.id, detail: model.owned_by }))
    },
    enabled: open && available,
    staleTime: 300_000,
    retry: false,
  })
  const save = useMutation({
    mutationKey: ['provider-config', user],
    mutationFn: ({ targetUser, model }: { targetUser: string; model: string }) =>
      saveUserConfig(client, targetUser, { provider: { model } }),
    onSettled: () => setPendingModel(''),
  })
  const models = Array.from(new Map((modelsQuery.data ?? []).map((model) => [model.id, model])).values())
  const searchable = models.length >= SEARCH_MIN_OPTIONS
  const visibleModels = !searchable ? models : models.filter((model) => `${model.id} ${model.detail}`.toLocaleLowerCase()
    .includes(search.trim().toLocaleLowerCase()))
  const discoveryError = modelsQuery.error instanceof ApiError
    ? modelsQuery.error.status === 404 && modelsQuery.error.code === 'not_found'
      ? tr('当前后端尚未加载模型列表接口，请重启智能体后重试。')
      : modelsQuery.error.message
    : tr('请刷新重试或检查 Provider 配置。')

  useEffect(() => {
    // 切用户/协议/端点、开始运行时，不保留旧列表或错误。
    setOpen(false)
    setSearch('')
    forceRefreshRef.current = false
    save.reset()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user, protocol, provider?.base_url, disabled])

  useEffect(() => {
    if (!blocked && (save.isSuccess || save.isError) && document.activeElement === document.body) triggerRef.current?.focus()
  }, [blocked, save.isSuccess, save.isError])

  useLayoutEffect(() => {
    if (!open || modelsQuery.isPending) return
    if (!searchable) setSearch('')
    const focus = searchRef.current ?? popoverRef.current?.querySelector<HTMLButtonElement>('[role=option]:enabled')
      ?? popoverRef.current?.querySelector('button')
    focus?.focus({ preventScroll: true })
  }, [open, searchable, modelsQuery.isPending])

  useEffect(() => {
    if (!open) return
    const dismiss = (event: PointerEvent) => {
      const target = event.target as Node
      if (!triggerRef.current?.contains(target) && !popoverRef.current?.contains(target)) setOpen(false)
    }
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      event.preventDefault()
      event.stopPropagation()
      setOpen(false)
      triggerRef.current?.focus()
    }
    document.addEventListener('pointerdown', dismiss)
    document.addEventListener('keydown', escape, true)
    return () => {
      document.removeEventListener('pointerdown', dismiss)
      document.removeEventListener('keydown', escape, true)
    }
  }, [open])

  const openPicker = () => {
    if (blocked) return
    if (!save.isError) setSearch('')
    save.reset()
    setOpen((current) => !current)
  }
  const refreshModels = async () => {
    forceRefreshRef.current = true
    try { return await modelsQuery.refetch() } finally { forceRefreshRef.current = false }
  }

  return <>
    <button ref={triggerRef} type="button" className={`model-pill ${styles.trigger} ${spring.trigger}`}
      aria-label={tr("输入框切换模型")} aria-haspopup="dialog" aria-expanded={open}
      aria-controls={open ? listId : undefined} disabled={blocked} aria-busy={Boolean(pendingModel)}
      title={disabled ? tr('当前对话运行或操作中，结束后可切换模型') : available ? tr('切换模型') : tr('请先配置 Provider')}
      onClick={openPicker}
      onKeyDown={(event) => {
        if (event.key === 'ArrowDown' && !open && !blocked) { event.preventDefault(); openPicker() }
      }}>
      <KemoIcon name="cpu" size={14} /><span>{provider?.model || tr('尚未配置模型')}</span>
      <KemoIcon className={pendingModel ? undefined : spring.arrow} name={pendingModel ? 'spinner' : 'chevronDown'} size={13} />
    </button>
    {pendingModel && <span className={styles.status} role="status">{tr('正在切换到 {model}', { model: pendingModel })}</span>}
    {save.isError && <span className={styles.error} role="alert">{tr('模型切换失败，已保留原模型，请重试。')}</span>}
    {popup && createPortal(
      <div {...popup} id={listId} className={styles.popover + ' ' + spring.pop} data-filtered={!!search || undefined} style={position}
        role="dialog" aria-label={tr("切换对话模型")}>
        <header className={styles.header}>
          <div><strong>{tr("切换模型")}</strong><small>{protocol === 'kemo' ? tr('KEMO · 内置模型目录') : tr('Chat · 模型 API 列表')}</small></div>
          <button type="button" className={styles.refresh} aria-label={tr("刷新模型列表")} title={tr("刷新模型列表")}
            aria-busy={modelsQuery.isFetching || undefined} disabled={modelsQuery.isFetching || configSaving}
            onClick={() => { void manualRefresh(refreshModels) }}>
            <KemoIcon name="refresh" />
          </button>
        </header>
        {searchable && <label className={styles.search}><Search size={15} />
          <input ref={searchRef} value={search} onChange={(event) => setSearch(event.target.value)}
            aria-label={tr("搜索可用模型")} placeholder={tr("搜索模型…")}
            onKeyDown={event => moveChoice(event, popoverRef.current)} />
        </label>}
        {modelsQuery.isFetching && <span className={styles.status} role="status">{tr("正在获取模型列表…")}</span>}
        {modelsQuery.isError && <div className={styles.error} role="alert">{tr("模型列表获取失败：")}{discoveryError}</div>}
        <div data-choice-scroll className={styles.options} role="listbox" aria-label={tr("可用对话模型")}
          onKeyDown={event => moveChoice(event, popoverRef.current)}>
          {visibleModels.map((model) => <button type="button" role="option" key={model.id}
            aria-label={[model.id, model.detail].filter(Boolean).join(' ')} aria-selected={model.id === provider?.model} disabled={configSaving || modelsQuery.isFetching}
            className={model.id === provider?.model ? styles.selected : ''}
            onClick={() => {
              setOpen(false)
              triggerRef.current?.focus()
              if (model.id === provider?.model) return
              setPendingModel(model.id)
              save.mutate({ targetUser: user, model: model.id })
            }}>
            <span><strong><Match label={model.id} query={search} /></strong>{model.detail && <small>{model.detail}</small>}</span>
            <ChoiceMark />
          </button>)}
          {!modelsQuery.isPending && !modelsQuery.isError && !visibleModels.length
            && <span className={styles.status}>{search ? tr('没有匹配的模型') : tr('当前接口未返回可用模型')}</span>}
        </div>
      </div>, document.body,
    )}
  </>
}
