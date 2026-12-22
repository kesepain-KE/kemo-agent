import { t } from '../i18n'
import { ChoiceSelect } from './SpringSelect'
import { KemoIcon } from './KemoIcon'
import {
  reasoningEffortOptions,
  type ReasoningEffort,
  type ReasoningEffortOption,
} from '../reasoningEffort'

interface ReasoningEffortSelectProps {
  value: ReasoningEffort
  onChange: (value: ReasoningEffort) => void
  ariaLabel: string
  variant?: 'settings' | 'compact' | 'composer'
  disabled?: boolean
  options?: readonly ReasoningEffortOption[]
  emptyLabel?: string
}

export function ReasoningEffortSelect({
  value,
  onChange,
  ariaLabel,
  variant = 'settings',
  disabled = false,
  options = reasoningEffortOptions,
  emptyLabel = '思考能力不可用',
}: ReasoningEffortSelectProps) {
  const selected = options.find((option) => option.value === value)
    ?? options.find((option) => option.value === 'medium')
    ?? options[0]
  const composer = variant === 'composer'
  const compact = variant === 'compact'
  return <ChoiceSelect label={ariaLabel} listLabel={`${ariaLabel}选项`} value={value} options={options}
    onChange={onChange} disabled={disabled || !options.length}
    layout={{ minWidth: composer ? 0 : compact ? 280 : 260, maxHeight: 360, preferAbove: composer, align: composer ? 'start' : 'end' }}
    containerClass={`reasoning-effort-select ${composer ? 'reasoning-effort-composer' : variant}`}
    triggerClass={`reasoning-effort-trigger${composer ? ' model-pill' : ''}`}
    menuClass={`reasoning-effort-popover${composer ? ' composer-reasoning-popover' : compact ? ' model-reasoning-popover' : ''}`}
    prefix={composer && <KemoIcon name="gauge" size={14} />}>
    {composer && <span className="reasoning-prefix">{t('思考档位')} · </span>}{selected ? (variant === 'settings' ? selected.settingsLabel : selected.label) : emptyLabel}
  </ChoiceSelect>
}
