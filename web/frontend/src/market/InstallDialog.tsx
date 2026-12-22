import { SpringSelect } from '../components/SpringSelect'
import { useId, useRef, useState, type FormEvent } from 'react'
import { t } from '../i18n'
import { randomUUID } from '../randomId'
import { KemoIcon } from '../components/KemoIcon'
import { confirmTask, type ConfirmTask, type Preview, type Question } from './api'
import { actionLabels, MarketDialog, MarketDismiss, MarketProblem, scopeLabels } from './shared'
import styles from './market.module.css'

type Answer = ConfirmTask['answers'][string]
type Answers = ConfirmTask['answers']
type Field = { id: string; question: Question; required: boolean; secret: boolean }

function QuestionControl({ field, value, onChange }: {
  field: Field; value?: Answer; onChange: (value: Answer | undefined) => void
}) {
  const { question, required } = field
  const ui = question['x-ui']
  const id = useId()
  const options = question.enum || question.items?.enum || []
  const [custom, setCustom] = useState(() => ui === 'select' && typeof value === 'string' && !options.includes(value))
  const [reveal, setReveal] = useState(false)
  const selected = Array.isArray(value) ? value : []
  const label = (question.title || field.id) + (required ? ' *' : '')
  const descId = question.description ? `${id}-description` : undefined
  if (ui === 'multiselect') return <fieldset className={styles.field} aria-describedby={descId}>
    <legend>{label}</legend>
    {question.description && <small id={descId}>{question.description}</small>}
    <div className={styles.options}>{options.map(option => <label key={option}>
      <input type="checkbox" checked={selected.includes(option)} onChange={event => onChange(event.target.checked
        ? [...selected, option] : selected.filter(item => item !== option))} />{option}
    </label>)}</div>
    {(question.allow_custom ?? !options.length) && <textarea aria-label={t('自定义选项（每行一个）')} rows={2}
      placeholder={t('自定义选项（每行一个）')}
      defaultValue={selected.filter(item => !options.includes(item)).join('\n')}
      onChange={event => onChange([...new Set([...selected.filter(item => options.includes(item)),
        ...event.target.value.split('\n').map(line => line.trim()).filter(Boolean)])])} />}
  </fieldset>
  return <div className={styles.field}>
    <label htmlFor={id}>{label}</label>
    {question.description && <small id={descId}>{question.description}</small>}
    {ui === 'select' ? <>
      <SpringSelect id={id} required={required} aria-describedby={descId} value={custom ? 'custom' : typeof value === 'string' && options.includes(value) ? String(options.indexOf(value)) : ''}
        onChange={event => {
          const next = event.target.value
          setCustom(next === 'custom')
          onChange(next && next !== 'custom' ? options[Number(next)] : undefined)
        }}>
        <option value="">{t('请选择')}</option>
        {options.map((option, index) => <option key={option} value={index}>{option}</option>)}
        {question.allow_custom && <option value="custom">{t('自定义')}</option>}
      </SpringSelect>
      {custom && <input aria-label={t('自定义')} required={required} value={String(value ?? '')} onChange={event => onChange(event.target.value)} />}
    </> : ui === 'boolean' ? <SpringSelect id={id} required={required} aria-describedby={descId}
      value={value === undefined ? '' : String(value)} onChange={event => onChange(event.target.value === '' ? undefined : event.target.value === 'true')}>
      <option value="">{t('请选择')}</option><option value="true">{t('是')}</option><option value="false">{t('否')}</option>
    </SpringSelect> : ui === 'textarea' ? <textarea id={id} required={required} rows={3} aria-describedby={descId}
      minLength={question.minLength} maxLength={question.maxLength} value={String(value ?? '')} onChange={event => onChange(event.target.value)} />
      : <div className={styles.inputRow}>
        <input id={id} type={ui === 'number' ? 'number' : ui === 'secret' && !reveal ? 'password' : 'text'}
          required={required} aria-describedby={descId} autoComplete={field.secret ? 'new-password' : undefined} spellCheck={!field.secret}
          step={ui === 'number' ? 'any' : undefined} min={question.minimum} max={question.maximum}
          minLength={question.minLength} maxLength={question.maxLength} value={String(value ?? '')}
          onChange={event => onChange(ui !== 'number' ? event.target.value : event.target.value === '' ? undefined : event.target.valueAsNumber)} />
        {field.secret && <button type="button" className={styles.iconButton} aria-label={t(reveal ? '隐藏密钥' : '显示密钥')}
          onClick={() => setReveal(!reveal)}><KemoIcon name={reveal ? 'eyeOff' : 'eye'} /></button>}
      </div>}
  </div>
}

function validate(field: Field, value?: Answer) {
  const q = field.question
  if (value === undefined || value === '' || (Array.isArray(value) && !value.length)) return !field.required
  if (q['x-ui'] === 'boolean') return typeof value === 'boolean'
  if (q['x-ui'] === 'number') {
    return typeof value === 'number' && Number.isFinite(value) && value >= (q.minimum ?? -Infinity) && value <= (q.maximum ?? Infinity)
  }
  const options = q.enum || q.items?.enum
  if (q['x-ui'] === 'multiselect') {
    return Array.isArray(value) && value.length >= (q.minItems ?? 0) && value.length <= (q.maxItems ?? Infinity)
      && (!options || q.allow_custom || value.every(item => options.includes(item)))
  }
  return typeof value === 'string' && value.length >= (q.minLength ?? 0) && value.length <= (q.maxLength ?? Infinity)
    && (!options || q.allow_custom || options.includes(value))
}

export function InstallDialog({ user, preview, onClose, onQueued }: {
  user: string; preview: Preview; onClose: () => void; onQueued: () => void
}) {
  const fields: Field[] = [preview.questions_schema, preview.secret_questions_schema].flatMap((schema, index) =>
    Object.entries(schema?.properties || {}).map(([id, question]) => ({ id, question, required: schema!.required.includes(id), secret: index === 1 })))
  const [answers, setAnswers] = useState<Answers>(() => Object.fromEntries(fields
    .filter(field => !field.secret && field.question.default !== undefined).map(field => [field.id, field.question.default!])))
  const [secrets, setSecrets] = useState<Record<string, string>>({})
  const [authorize, setAuthorize] = useState(false)
  const [keep, setKeep] = useState(true)
  const [error, setError] = useState<unknown>(null)
  const [invalid, setInvalid] = useState<string[]>([])
  const [expired, setExpired] = useState(false)
  const [busy, setBusy] = useState(false)
  const submitting = useRef(false)
  const request = useRef('')
  const submit = async (event: FormEvent) => {
    event.preventDefault()
    if (submitting.current || (preview.setup && !authorize)) return
    if (preview.expires_at && Date.parse(preview.expires_at) <= Date.now()) {
      setExpired(true); setSecrets({}); return
    }
    const invalidFields = fields.filter(field => !validate(field, (field.secret ? secrets : answers)[field.id]))
    setInvalid(invalidFields.map(field => `${field.secret}:${field.id}`))
    if (invalidFields.length) return
    submitting.current = true; setBusy(true); setError(null)
    try {
      request.current ||= randomUUID()
      await confirmTask(user, {
        ...(preview.setup ? { authorize_setup: authorize } : {}),
        preview_id: preview.preview_id, request_id: request.current, answers,
        secret_answers: Object.fromEntries(Object.entries(secrets).filter(([, value]) => value !== '')),
        ...(preview.action === 'uninstall' ? { keep_data: keep } : {}),
      })
      setSecrets({})
      onQueued()
    } catch (cause) {
      setError(cause)
      setSecrets({})
    } finally {
      submitting.current = false; setBusy(false)
    }
  }
  const items = [
    ['权限', preview.permissions], ['网络域名', preview.network_domains], ['目标路径', preview.targets],
    ['变更', preview.changes], ['依赖', preview.dependencies],
  ] as const
  return <MarketDialog title={`${t(actionLabels[preview.action])} · ${preview.name}`} onClose={onClose} busy={busy}>
    <form className={styles.dialogBody} onSubmit={event => void submit(event)}>
      <p>{preview.version && <>v{preview.version} · </>}{t('安装作用域')}：{t(scopeLabels[preview.install_scope])}
        {preview.restart_required && <> · {t('需要重启')}</>}</p>
      {preview.binding_scope && <p>{t('绑定作用域')}：{t(scopeLabels[preview.binding_scope])}</p>}
      <dl className={styles.facts}>{items.filter(([, values]) => values.length > 0).map(([label, values]) =>
        <div key={label}><dt>{t(label)}</dt><dd>{values.map((value, index) => <div key={index}>{value}</div>)}</dd></div>)}
        {preview.package_sha256 && <div><dt>SHA-256</dt><dd><code>{preview.package_sha256}</code></dd></div>}
      </dl>
      {preview.setup && <fieldset className={styles.questionSet} disabled={busy}>
        <legend>{t('外部部署')}</legend>
        <p>{preview.setup.summary}</p>
        <div className={styles.tags}>
          {preview.setup.external_network && <span>{t('联网下载')}</span>}
          {preview.setup.executes_build && <span>{t('执行构建')}</span>}
          {preview.setup.starts_service && <span>{t('启动服务')}</span>}
          <span>{t('保留用户数据')}</span>
        </div>
        <p className={styles.muted}>{preview.setup.component} / {preview.setup.guide}</p>
        <p>{t('安装助手会以本机权限执行命令、读写文件。只对信任的包授权；需先在高级设置开启增强部署。')}</p>
        <label className={styles.check}>
          <input type="checkbox" checked={authorize} onChange={e => setAuthorize(e.target.checked)} />
          {t('允许本次安装后部署外部依赖')}
        </label>
      </fieldset>}
      {preview.action === 'uninstall' && <label className={styles.check}>
        <input type="checkbox" checked={keep} disabled={!preview.can_remove_data || busy} onChange={event => setKeep(event.target.checked)} />
        {t('保留配置和数据')}
      </label>}
      {fields.some(field => field.secret) && <p className={styles.muted}>{t('密钥单独提交，不保存在浏览器中。')}</p>}
      <fieldset className={styles.questionSet} disabled={busy}>
        {fields.map(field => {
          const key = `${field.secret}:${field.id}`
          return <div key={key}>
            <QuestionControl field={field} value={(field.secret ? secrets : answers)[field.id]}
              onChange={value => {
                setInvalid(current => current.filter(name => name !== key))
                if (field.secret) setSecrets(current => ({ ...current, [field.id]: String(value ?? '') }))
                else setAnswers(current => {
                  const next = { ...current }
                  if (value === undefined) delete next[field.id]
                  else next[field.id] = value
                  return next
                })
              }} />
            {invalid.includes(key) && <small className={styles.fieldError} role="alert">{t('请检查此项答案。')}</small>}
          </div>
        })}
      </fieldset>
      {expired && <p className={styles.fieldError} role="alert">{t('预览已过期，请重新打开。')}</p>}
      {error != null && <MarketProblem error={error} />}
      <footer className={styles.dialogActions}>
        <MarketDismiss disabled={busy}>{t('取消')}</MarketDismiss>
        <button type="submit" className={styles.primaryButton} disabled={busy || expired || (!!preview.setup && !authorize)}><KemoIcon name="packageCheck" />
          {t(busy ? '正在提交…' : '确认并加入安装队列')}</button>
      </footer>
    </form>
  </MarketDialog>
}
