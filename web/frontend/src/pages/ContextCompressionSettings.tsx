import { useId } from 'react'
import { translate, type Language } from '../i18n'
import type { ContextCompressionMode, OverviewResponse } from '../types/api'
import { NumberInput, SettingRow, type GlobalConfigDraft } from './settingsSupport'

const modes: Record<ContextCompressionMode, string> = {
  fixed_ratio: '固定比例',
  soft_limit: '手动软上限',
  auto: '自动阈值',
}

interface Props {
  draft: GlobalConfigDraft['agents']
  saved: GlobalConfigDraft['agents']
  snapshot?: OverviewResponse['context_snapshot']
  runId: string
  running: boolean
  language: Language
  onChange: (value: GlobalConfigDraft['agents']) => void
}

export function ContextCompressionSettings({ draft, saved, snapshot, runId, running, language, onChange }: Props) {
  const id = useId()
  const mode = draft.context_compression_mode
  const policy = snapshot?.context_policy
  const t = (text: string) => translate(text, language)
  const live = running && policy?.scope === 'run' && (!runId || policy.run_id === runId)
  const effective = live || (!running && (policy?.scope === 'default' || policy?.scope === 'session'))
  const actualMode = effective ? policy.mode : saved.context_compression_mode
  const threshold = effective ? snapshot?.compression_threshold : undefined
  const tokenLabel = typeof threshold === 'number' ? threshold.toLocaleString(language) + ' Token' : undefined
  const settingLabel = mode === 'soft_limit' ? '活跃上下文软上限' : '压缩阈值'

  return <div className="context-policy-settings">
    <SettingRow title="实际模式" description={live ? '当前运行' : running ? '等待运行快照' : '下次运行'}
      control={<div className="context-policy-actual" role="status">
        <strong>{running && !live ? '—' : t(modes[actualMode])}</strong>
        {tokenLabel ? <span>{tokenLabel}</span> : threshold === null && <span>{t('软压缩暂缓')}</span>}
      </div>} />
    <SettingRow title="压缩模式" source="global" description="保存后用于新运行。"
      control={<div className="context-policy-segments" role="radiogroup" aria-label={t('压缩模式')}>
        {(Object.keys(modes) as ContextCompressionMode[]).map(value => <label key={value}>
          <input type="radio" name={id} value={value} checked={mode === value} onChange={() => onChange({
            ...draft,
            context_compression_mode: value,
            max_active_context_tokens: value === 'soft_limit' ? draft.max_active_context_tokens || 384_000 : draft.max_active_context_tokens,
          })} />
          <span>{t(modes[value])}</span>
        </label>)}
      </div>} />
    <SettingRow title={settingLabel}
      description={mode === 'soft_limit' ? '取手填值与有效输入上限的 80% 中较小者。'
        : mode === 'auto' ? '按模型容量和压后任务状态自动调整。' : '按模型有效输入容量计算。'}
      control={mode === 'soft_limit'
        ? <NumberInput label={t(settingLabel)} min={1} value={draft.max_active_context_tokens}
          onChange={value => onChange({ ...draft, max_active_context_tokens: value })} />
        : <span className="context-policy-value">{mode === 'fixed_ratio' ? '80%' : '128K–864K Token'}</span>} />
  </div>
}
