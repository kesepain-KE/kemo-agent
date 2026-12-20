import { memo, useMemo, useRef, useState } from 'react'
import { DocumentMarkdown } from '../components/DocumentMarkdown'
import { ReferenceIcon } from '../components/KemoIcon'
import { t as tr } from '../i18n'
import type { RuntimeStatusResponse } from '../types/api'
import { copyText, fmtThousands, statusText } from './shared.js'
import styles from './RuntimePrompt.module.css'

type Prompt = RuntimeStatusResponse['prompt']
const labels: Record<string, string> = {
  user_soul: '用户人格', global_soul: '全局人格', agents: '运行手册', agents_manual: '运行手册',
  global_subagent_registry: '全局子智能体', user_subagent_registry: '用户子智能体',
  global_agents: '全局子智能体', user_agents: '用户子智能体', plugins: '工具插件', skills: '技能指令',
  permanent_memory: '永久记忆', important_memory: '临时重要记忆', task_plan: '任务计划',
  expansions: '拓展数据', expand_data: '拓展数据', perception: '感知数据',
  'temporary_memory:half_year': '半年记忆', 'temporary_memory:one_month': '月记忆',
  'temporary_memory:seven_days': '周记忆',
}

// 与 _render_prompt_sections 的顺序、分隔符和 Python 字符计数一致，不在正文里搜索同名标记。
function splitPrompt(prompt: Prompt) {
  const chars = Array.from(prompt.content)
  const parts = new Map<string, string>()
  let start = 0
  for (const entry of prompt.components) {
    if (!entry.chars || entry.state === 'disabled') continue
    if (parts.size) {
      if (chars[start] !== '\n' || chars[start + 1] !== '\n') return null
      start += 2
    }
    const marker = '[' + entry.name + ']\n'
    const end = start + Array.from(marker).length + entry.chars
    const part = chars.slice(start, end).join('')
    if (end > chars.length || !part.startsWith(marker) || parts.has(entry.id)) return null
    parts.set(entry.id, part)
    start = end
  }
  return start === chars.length ? parts : null
}

const Body = memo(DocumentMarkdown)

export function RuntimePrompt({ prompt }: { prompt: Prompt }) {
  const parts = useMemo(() => splitPrompt(prompt), [prompt])
  const [selected, select] = useState('')
  const pane = useRef<HTMLDivElement>(null)
  const sections = useRef(new Map<string, HTMLElement>())
  function jump(id: string) {
    const host = pane.current
    const target = sections.current.get(id)
    if (!host || !target) return
    select(id)
    const rect = host.getBoundingClientRect()
    const behavior = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth'
    host.scrollTo({ top: host.scrollTop + target.getBoundingClientRect().top - rect.top - 12, behavior })
    if (rect.top < 0 || rect.top > window.innerHeight - 100) host.scrollIntoView({ block: 'nearest', behavior })
  }
  return <section className={'card ' + styles.panel}>
    <div className={'card-head ' + styles.header}>
      <div className="section-title"><ReferenceIcon name="fileCode" small />{tr('系统提示词与拼接状态')}</div>
      <div className={styles.summary}>
        <span>{fmtThousands(prompt.total_chars)} {tr('字符')}</span>
        <span>≈ {fmtThousands(prompt.estimated_tokens)} Tokens</span><span className="badge">{tr('估算值')}</span>
      </div>
    </div>
    <div className={styles.layout}>
      <div ref={pane} className={styles.content} tabIndex={0} aria-label={tr('系统提示词上下文')}>
        {parts?.size ? Array.from(parts, ([id, text]) =>
          <section key={id} data-section={id} className={styles.part} data-selected={selected === id}
            ref={node => { if (node) sections.current.set(id, node); else sections.current.delete(id) }}>
            <Body content={text} />
          </section>) : <Body content={prompt.content || tr('（本次提示词为空）')} />}
      </div>
      <div className={styles.modules} role="group" aria-label={tr('模块')}>
        {prompt.components.map(item => {
          const label = tr(labels[item.name] || item.name)
          const sources = item.source_files.join('\n')
          const enabled = !!parts?.has(item.id)
          const state = item.state === 'injected' ? tr('已注入') : item.state === 'truncated' ? tr('已截断') : statusText(item.state)
          return <div className={styles.module} key={item.id} data-selected={enabled && item.id === selected}>
            <button className={styles.jump} disabled={!enabled} aria-pressed={enabled && item.id === selected}
              onClick={() => jump(item.id)}>
              <span className={styles.name}>{label}</span>
              <span className={'badge ' + (item.state === 'truncated' ? 'badge-warning' : item.state === 'injected' ? 'badge-success' : '')}>{state}</span>
              <small>{item.injected_items}/{item.original_items} {tr('项')} · {fmtThousands(item.chars)} {tr('字符')}</small>
              <small>{fmtThousands(item.tokens)} Tokens</small>
            </button>
            <button className="icon-btn" disabled={!sources} aria-label={tr('复制') + ' · ' + label + ' · ' + tr('来源')}
              title={sources || tr('无来源文件')} onClick={() => void copyText(sources)}><ReferenceIcon name="copy" small /></button>
          </div>
        })}
        {!prompt.components.length && <div className="runtime-muted">{tr('本次暂无拼接组件')}</div>}
      </div>
    </div>
  </section>
}
