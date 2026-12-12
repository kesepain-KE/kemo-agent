import { useCallback, useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { marketKey, refreshSources } from './api'

const INTERVAL = 5 * 60_000
const catalogs = new Set(['catalog', 'sources', 'favorites', 'installations', 'diagnostics', 'package', 'method'])

export function useMarketRefresh(user: string, visible: boolean) {
  const client = useQueryClient()
  const pending = useRef(false)
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState<{ message: string; failed?: boolean } | null>(null)
  const [error, setError] = useState<unknown>(null)
  const refresh = useCallback(async (manual: boolean) => {
    if (pending.current) return
    pending.current = true
    setBusy(true)
    if (manual) {
      setNotice(null)
      setError(null)
    }
    try {
      const { results } = await refreshSources(user, manual)
      await client.invalidateQueries({
        queryKey: marketKey(user),
        predicate: query => catalogs.has(String(query.queryKey[2])),
      })
      if (!manual) return
      const failed = results.filter(row => row.outcome === 'failed')
      if (!results.length) setNotice({ message: '没有启用的索引源' })
      else if (failed.length === results.length) {
        setNotice({ failed: true, message: failed.some(row => row.source?.has_snapshot)
          ? '刷新失败，当前显示上次成功读取的数据。' : '索引刷新失败' })
      } else if (results.some(row => row.outcome !== 'refreshed' || row.source?.partial)) {
        setNotice({ message: '部分索引源未完成刷新或暂不可用' })
      } else setNotice({ message: '已刷新发布索引' })
    } catch (cause) {
      if (manual) setError(cause)
    } finally {
      pending.current = false
      setBusy(false)
    }
  }, [client, user])

  useEffect(() => {
    if (!visible) return
    const check = () => {
      if (document.visibilityState === 'visible') void refresh(false)
    }
    check()
    document.addEventListener('visibilitychange', check)
    const timer = window.setInterval(check, INTERVAL)
    return () => {
      document.removeEventListener('visibilitychange', check)
      window.clearInterval(timer)
    }
  }, [visible, refresh])

  useEffect(() => {
    if (notice?.message !== '已刷新发布索引') return
    const timer = window.setTimeout(() => setNotice(null), 4500)
    return () => window.clearTimeout(timer)
  }, [notice])

  return { refresh, busy, notice, error }
}
