import { t } from '../i18n'
import { KemoIcon } from './KemoIcon'

// 反馈由剪贴板回执驱动，两行共享同一宽度，不推挤邻近的消息操作。
export function CopyLabel({ copied, size = 13 }: { copied: boolean; size?: number }) {
  return <>
    <KemoIcon name={copied ? 'check' : 'copy'} size={size} />
    <span className="copy-roll" aria-hidden="true" data-copied={copied}
      data-other={copied ? t('复制') : t('已复制')}>
      <span>{copied ? t('已复制') : t('复制')}</span>
    </span>
  </>
}
