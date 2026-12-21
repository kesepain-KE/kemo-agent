import { useEffect, useState } from 'react'
import { t } from '../i18n'
import { KemoIcon } from './KemoIcon'
import styles from './SaveButton.module.css'

type Props = {
  label: string
  disabled?: boolean
  size?: 'small' | 'normal' | 'large'
  onSave: () => Promise<boolean> | void
}

export function SaveButton({ label, disabled, size = 'normal', onSave }: Props) {
  const [phase, setPhase] = useState<'idle' | 'pending' | 'saved'>('idle')
  const pending = phase === 'pending'
  const saved = phase === 'saved'
  useEffect(() => {
    if (!saved) return
    const timer = window.setTimeout(() => setPhase('idle'), 1800)
    return () => window.clearTimeout(timer)
  }, [saved])

  async function submit() {
    if (pending || disabled) return
    const result = onSave()
    // 校验未通过或没有改动时不发请求；只有明确的成功回执才能亮勾。
    if (!result) { setPhase('idle'); return }
    setPhase('pending')
    try {
      setPhase(await result === true ? 'saved' : 'idle')
    } catch {
      // 错误详情由调用方原有的表单或通知展示。
      setPhase('idle')
    }
  }

  return <span className={styles.frame} data-size={size} data-label={label}>
    <button type="button" className={styles.action} data-phase={phase} disabled={disabled || pending}
      aria-busy={pending} aria-label={pending ? t('保存中…') : label}
      title={saved ? t('已保存') : label} onClick={submit}>
      <span className={styles.label} aria-hidden="true">
        <KemoIcon name={pending ? 'spinner' : 'save'} size={14} />{label}
      </span>
      <svg className={styles.check} aria-hidden="true" viewBox="0 0 24 24">
        <path d="M5 12.5 10 17.5 19.5 7" pathLength="1" />
      </svg>
    </button>
    {saved && <span className={styles.burst} aria-hidden="true" />}
    <span aria-live="polite" className="sr-only">{saved ? t('已保存') : ''}</span>
  </span>
}
