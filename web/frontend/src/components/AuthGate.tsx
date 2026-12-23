import { t as tr, useLanguage } from '../i18n'
import { Fragment, ReactNode, useEffect } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { LoaderCircle, RefreshCw } from 'lucide-react'
import { Navigate, useLocation } from 'react-router-dom'
import {
  AUTH_REQUIRED_EVENT,
  getAuthStatus,
} from '../api/client'
import { bindDraftSession, useChatDraftStore } from '../store/chatDrafts'
import { useKnowledgeClipboard } from '../store/knowledgeClipboard'
import { useWorkspaceStore } from '../store/workspace'
import type { AuthStatusResponse } from '../types/api'
import { memberPages } from './appShellConfig'
import { AuthPage } from '../pages/AuthPage'
import { AuthLayout } from './AuthLayout'
import styles from '../pages/AuthPage.module.css'

interface AuthGateProps {
  children: ReactNode
}

export function AuthGate({ children }: AuthGateProps) {
  useLanguage()
  const location = useLocation()
  const client = useQueryClient()
  const query = useQuery({
    queryKey: ['auth-status'],
    queryFn: async ({ signal }) => {
      const next = await getAuthStatus(signal)
      if (signal.aborted) return next
      const current = client.getQueryData<AuthStatusResponse>(['auth-status'])
      if (current?.actor && (current.actor !== next.actor || current.profile !== next.profile || current.role !== next.role)) {
        useChatDraftStore.getState().clearAll()
        useWorkspaceStore.setState({ users: {} })
        useKnowledgeClipboard.getState().clear()
        client.removeQueries({ predicate: query => query.queryKey[0] !== 'auth-status' })
      }
      bindDraftSession(next)
      return next
    },
    retry: false,
    staleTime: 0,
  })

  const { refetch } = query
  useEffect(() => {
    const refresh = () => { void refetch() }
    window.addEventListener(AUTH_REQUIRED_EVENT, refresh)
    return () => window.removeEventListener(AUTH_REQUIRED_EVENT, refresh)
  }, [refetch])

  useEffect(() => {
    const current = new URLSearchParams(location.search)
    if (!current.has('token')) return
    current.delete('token')
    const queryString = current.toString()
    window.history.replaceState(
      window.history.state,
      '',
      `${location.pathname}${queryString ? `?${queryString}` : ''}${location.hash}`,
    )
  }, [location.hash, location.pathname, location.search])

  if (query.isLoading) {
    return <AuthLayout><div className={`${styles.card} ${styles.state}`} role="status"><LoaderCircle className="spin" size={22} aria-hidden="true" /><strong>{tr('正在检查访问状态')}</strong></div></AuthLayout>
  }
  if (query.isError || !query.data) {
    return <AuthLayout><div className={`${styles.card} ${styles.state}`} role="alert"><h1>{tr('无法连接 Web 认证服务')}</h1><p>{tr('请确认后端已经启动，然后重试。')}</p><button className={styles.submit} onClick={() => void query.refetch()}><RefreshCw size={15} aria-hidden="true" />{tr('重新连接')}</button></div></AuthLayout>
  }
  if (query.data.authenticated) {
    const { role, profile } = query.data
    if (role === 'member' && profile) {
      const params = new URLSearchParams(location.search)
      const allowed = memberPages.has(location.pathname)
      if (!allowed || params.get('user') !== profile) {
        if (params.get('user') !== profile) params.delete('session')
        params.set('user', profile)
        params.delete('token')
        return <Navigate replace to={{ pathname: allowed ? location.pathname : '/chat', search: params.toString() }} />
      }
    }
    return <Fragment key={JSON.stringify([query.data.actor, role, profile])}>{children}</Fragment>
  }
  return (
    <AuthPage
      key={query.data.stage || (query.data.methods.token ? 'token' : 'password')}
      status={query.data}
      onAuthenticated={async () => { await query.refetch() }}
    />
  )
}
