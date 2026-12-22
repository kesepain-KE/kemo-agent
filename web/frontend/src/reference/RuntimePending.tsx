import { useEffect, useState } from 'react'
import { t } from '../i18n'

export function RuntimePending() {
  const [visible, setVisible] = useState(false)
  useEffect(() => {
    const timer = window.setTimeout(() => setVisible(true), 200)
    return () => window.clearTimeout(timer)
  }, [])
  return visible ? <div className="runtime-muted" role="status">{t('正在读取真实数据…')}</div> : null
}
