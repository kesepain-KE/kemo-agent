import { ShieldCheck } from 'lucide-react'
import { t } from '../i18n'
import type { WorkspaceItem, WorkspacePage } from './types'
import styles from './Workbench.module.css'

export const permissionLabels: Record<string, string> = {
  'module.status.read': '读取本模块状态与采集数据',
  'module.config.read': '读取本模块配置（密钥仅显示是否已设置）',
  'module.config.write': '修改本模块配置',
  'module.action.invoke': '执行本模块声明的操作',
}

export function needsPagePermission(item: WorkspaceItem, page: WorkspacePage) {
  return page.type === 'web' && page.permissions?.some(value => !item.granted_permissions.includes(value))
}

export function PagePermission({ page, disabled, onGrant }: {
  page: WorkspacePage; disabled: boolean; onGrant: () => void
}) {
  return <div className={styles.permissionArea}>
    <ShieldCheck size={20} /><div><strong>{t('插件页面需要授权')}</strong><p>{t('由实例管理员审查后授予本模块能力。')}</p>
    <ul>{page.permissions?.map(value => <li key={value}>{t(permissionLabels[value] || value)}</li>)}</ul>
    <button type="button" disabled={disabled} onClick={onGrant}>{t('审查并授权')}</button></div>
  </div>
}
