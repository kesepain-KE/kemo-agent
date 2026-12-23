import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { getVersionCheck } from '../api/client'
import { KemoIcon } from '../components/KemoIcon'
import { RefreshActionButton } from '../components/ModuleUi'
import { t as tr } from '../i18n'
import { copyText } from '../utils/clipboard'
import { versionCheckTime, versionLabel } from './settingsSupport'

export function SettingsVersionCheck() {
  const client = useQueryClient()
  const [versionCopyState, setVersionCopyState] = useState<'idle' | 'copied' | 'failed'>('idle')
  const versionCheckQuery = useQuery({
    queryKey: ['version-check'],
    queryFn: ({ signal }) => getVersionCheck(undefined, signal),
    staleTime: 180_000,
  })
  const versionCheckMutation = useMutation({
    mutationFn: () => getVersionCheck(true),
    onSuccess: (data) => client.setQueryData(['version-check'], data),
  })
  const versionCheck = versionCheckQuery.data
  const versionCommands = versionCheck?.managed_install ? undefined : versionCheck?.commands
  const checkOnly = versionCommands && versionCommands.recommended === versionCommands.check
  const versionChecking = versionCheckQuery.isFetching || versionCheckMutation.isPending
  const checkVersionNow = () => {
    setVersionCopyState('idle')
    versionCheckMutation.mutate()
  }
  const copyVersionUpdateCommand = async () => {
    const command = versionCommands?.recommended
    if (!command) return
    try {
      await copyText(command)
      setVersionCopyState('copied')
    } catch {
      setVersionCopyState('failed')
    }
  }
  return (
    <article className="setting-section settings-version-check-section">
      <div className="setting-section-head"><strong>{tr('云端版本检查')}</strong><span>{tr('只比较 GitHub 正式版本，不会下载文件、修改代码或执行更新。')}</span></div>
      <div className="settings-version-check-head">
        <span className="settings-version-check-intro">
          <span className="settings-version-check-icon"><KemoIcon name="cloud" size={20} /></span>
          <span className="settings-version-check-copy">
            <strong>{versionChecking && !versionCheck ? tr('正在连接 GitHub…') : tr('检查是否存在新版本')}</strong>
            <small>{versionCheck?.checked_at ? tr('上次检查：{time}', { time: versionCheckTime(versionCheck.checked_at) }) : tr('进入此栏目后自动检查，也可以随时手动重新检查。')}</small>
          </span>
        </span>
        <RefreshActionButton pending={versionChecking} label={versionCheck ? tr('重新检查') : tr('检查新版本')}
          pendingLabel="检查中…" onClick={checkVersionNow} iconSize={14} />
      </div>

      {versionCheckQuery.isError || versionCheckMutation.isError ? <div className="settings-version-check-result error" role="status">
        <strong>{tr('版本检查请求失败')}</strong>
        <span>{tr('Web 服务暂时无法完成请求，请稍后重新检查。')}</span>
      </div> : null}

      {versionCheck?.status === 'check_failed' ? <div className="settings-version-check-result error" role="status">
        <strong>{tr('无法完成云端版本检查')}</strong>
        <span>{versionCheck.error?.message || tr('云端版本信息暂时不可用，请稍后重试。')}</span>
      </div> : null}

      {versionCheck?.status === 'up_to_date' ? <div className="settings-version-check-result success" role="status">
        <strong>{tr('当前已是最新版本')}</strong>
        <span>{tr('本地')} {versionLabel(versionCheck.local_version || '')} · {tr('云端')} {versionLabel(versionCheck.remote_version || '')}</span>
      </div> : null}

      {versionCheck?.status === 'local_newer' ? <div className="settings-version-check-result info" role="status">
        <strong>{tr('本地版本高于云端正式版本')}</strong>
        <span>{tr('本地')} {versionLabel(versionCheck.local_version || '')} · {tr('云端')} {versionLabel(versionCheck.remote_version || '')} · {tr('无需执行更新。')}</span>
      </div> : null}

      {versionCheck?.status === 'update_available' ? <>
        <div className="settings-version-check-result available" role="status">
          <strong>{versionCheck.root_update_available === false
            ? tr('发现组件更新')
            : <>{tr('发现新版本')} {versionLabel(versionCheck.remote_version || '')}</>}</strong>
          <span>{versionCheck.managed_install ? tr('请通过原安装渠道更新。')
            : checkOnly ? tr('部分本地版本较新，请先检查版本差异。')
            : tr('当前为 {version}。网页端不会替您更新，请在项目根目录的终端中执行下方命令。', { version: versionLabel(versionCheck.local_version || '') })}</span>
        </div>
        <div className="settings-version-components" aria-label={tr('云端组件版本差异')}>
          {(versionCheck.components || []).map((component) => <div key={component.id} className={`settings-version-component ${component.status}`}>
            <span><strong>{component.description}</strong><small>{component.id}</small></span>
            <code>{versionLabel(component.local_version)} → {versionLabel(component.remote_version)}</code>
            <b>{component.status === 'update_available' ? tr('待更新') : component.status === 'local_newer' ? tr('本地较新') : tr('已是最新')}</b>
          </div>)}
        </div>
        {versionCommands?.recommended ? <div className="settings-version-command">
          <span><small>{checkOnly ? tr('检查版本差异') : tr('推荐：完整更新')}</small><code>{versionCommands.recommended}</code></span>
          <button type="button" className={versionCopyState === 'copied' ? 'module-btn copy-feedback' : 'module-btn'} onClick={() => void copyVersionUpdateCommand()} aria-label={tr('复制更新命令')}>
            <KemoIcon name={versionCopyState === 'copied' ? 'check' : 'copy'} size={14} />
            {versionCopyState === 'copied' ? tr('已复制') : tr('复制命令')}
          </button>
          {versionCopyState === 'failed' ? <small className="settings-version-copy-error">{tr('复制失败，请手动选择命令。')}</small> : null}
        </div> : null}
      </> : null}
    </article>
  )
}
