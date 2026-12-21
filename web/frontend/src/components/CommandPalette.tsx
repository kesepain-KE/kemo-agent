import { useLayoutEffect, useRef, useState, type KeyboardEvent } from 'react'
import { ArrowLeft, Slash, X } from 'lucide-react'
import { t as tr } from '../i18n'
import type { SessionSummary } from '../types/api'
import { sessionDisplayName } from '../utils/sessionDisplayName'
import { CONVERSATION_COMMAND_EVENT, memberPages, navGroups, slashCommands, type ConversationCommandAction } from './appShellConfig'
import { KemoIcon } from './KemoIcon'

const hints: Record<string, [string, string, string]> = {
  '/chat': ['打开对话', '回到当前聊天与消息输入界面', 'chat conversation 对话'],
  '/tasks': ['查看任务中枢', '计划、Cron 与执行记录', 'task plan cron 任务'],
  '/knowledge': ['查询文件知识库', '用户、共享与全局知识文件', 'knowledge file search 知识库'],
  '/memory': ['打开记忆管理', '查看和管理全部记忆层级', 'memory improve 记忆'],
  '/agents': ['查看子智能体', '内置与用户子代理', 'agents subagent 子智能体'],
  '/skills': ['查看工具与技能', '工具与技能注册来源', 'skills tools 技能 工具'],
  '/sense': ['查看全局感知', '感知来源与注入闸门', 'sense perception 感知'],
  '/expand': ['查看拓展库存', '用户、共享与全局拓展模块', 'expand extensions 拓展'],
  '/files': ['浏览文件空间', '上传文件、生成产物与临时目录', 'files upload download tmp 文件'],
  '/messages': ['查看外部消息', '身份绑定与传输插件', 'message transport 外部消息'],
  '/status': ['打开运行状态', '上下文、Provider 与后台组件', 'runtime status context 运行状态'],
  '/settings': ['打开配置', 'Provider、上下文、权限与运行限制', 'settings config provider 配置'],
  '/profile': ['编辑用户资料', '头像、用户人格与全局人格', 'profile avatar soul 身份 人格'],
  '/store': ['能力市场', '/store', 'store market packages 扩展 安装'],
}

type Props = {
  member: boolean; inChat: boolean; running: boolean; ready: boolean; switching: boolean
  recent: SessionSummary[]; onClose: () => void
  onNavigate: (path: string) => void; onSession: (session: string) => void
}

export function CommandPalette({ member, inChat, running, ready, switching, recent, onClose, onNavigate, onSession }: Props) {
  const input = useRef<HTMLInputElement>(null)
  const [query, setQuery] = useState('')
  const [slash, setSlash] = useState(false)
  const needle = query.trim().toLocaleLowerCase()
  const matches = (...parts: string[]) => parts.join(' ').toLocaleLowerCase().includes(needle)
  const run = (action: () => void) => { onClose(); action() }
  const changeMode = (next: boolean) => { setQuery(''); setSlash(next) }
  useLayoutEffect(() => { input.current?.focus() }, [slash])

  function keyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (event.nativeEvent.isComposing || event.keyCode === 229) return
    const target = event.target
    if (event.key === 'Escape') {
      event.preventDefault()
      event.stopPropagation()
      onClose()
      return
    }
    if (event.key === 'Tab') {
      const nodes = event.currentTarget.querySelectorAll<HTMLElement>('input, button:enabled')
      const first = nodes[0], last = nodes[nodes.length - 1]
      if (event.shiftKey ? target === first : target === last) {
        event.preventDefault()
        const destination = event.shiftKey ? last : first
        destination.focus()
      }
      return
    }
    const items = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('button.command-item:enabled'))
    if (!items.length) return
    if (event.key === 'Enter' && target === input.current && needle) {
      event.preventDefault()
      if (items[0].classList.contains('danger')) items[0].focus()
      else items[0].click()
    }
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return
    event.preventDefault()
    const index = items.findIndex(item => item === target)
    const next = event.key === 'ArrowDown' ? index + 1 : index < 0 ? -1 : index - 1
    items[(next + items.length) % items.length].focus()
  }

  const dispatchConversationCommand = (action: ConversationCommandAction) => {
    window.dispatchEvent(new CustomEvent<ConversationCommandAction>(CONVERSATION_COMMAND_EVENT, { detail: action }))
  }
  const conversationCommands = [
    { id: 'new', label: '直接新建对话', detail: '不等待保存或关闭，旧对话由后台空闲回收处理', keywords: 'new conversation 直接 新建 多窗口', icon: 'newChat', action: () => dispatchConversationCommand('new') },
    { id: 'save', label: '保存此对话，创建新对话', detail: '提取记忆、保存当前归档并开启新上下文', keywords: 'save new conversation 保存 新建', icon: 'save', action: () => dispatchConversationCommand('save') },
    { id: 'clear', label: '清空此对话', detail: '删除当前归档，然后创建一个新对话', keywords: 'clear delete conversation 清空 删除', icon: 'trash', tone: 'danger', action: () => dispatchConversationCommand('clear') },
    { id: 'compress', label: '手动进行一次上下文压缩', detail: '按有效历史 Token 压缩，RAW 原文完整保留', keywords: 'compress context token 压缩 上下文', icon: 'compress', action: () => dispatchConversationCommand('compress') },
    { id: 'retry', label: '重新发送一次消息', detail: '撤销上一轮并重放原消息，不增加对话轮数', keywords: 'retry regenerate resend 重新发送 重新生成', icon: 'refresh', action: () => dispatchConversationCommand('retry') },
  ]

  const actions = conversationCommands.filter(c => matches(tr(c.label), tr(c.detail), c.keywords))
  const pages = navGroups.flatMap(g => g.items).filter(item => !member || memberPages.has(item.path)).map(item => {
    const [label, detail, keywords] = hints[item.path] ?? [item.label, item.path, '']
    return { path: item.path, label: tr(label), detail: tr(detail), keywords: keywords + ' ' + tr(item.label) }
  }).filter(c => matches(c.path, c.label, c.detail, c.keywords))
  const sessions = recent.filter(s => matches(sessionDisplayName(s), s.session_id))
  const reference = matches(tr('查看斜杠指令'), 'cli slash / 命令 参考')
  const commands = slashCommands.filter(c => matches(c.command, tr(c.description)))
  const empty = slash ? !commands.length : !actions.length && !pages.length && !sessions.length && !reference
  return <div className="command-layer show" onMouseDown={e => { if (e.target === e.currentTarget) { e.preventDefault(); onClose() } }}>
    <div className="command-box" data-popover="top-center" role="dialog" aria-label={tr('全局搜索与命令')} aria-modal="true" onKeyDown={keyDown}>
      <div className="command-search-row">
        {slash ? <button type="button" className="command-back" onClick={() => changeMode(false)} aria-label={tr('返回快捷指令')}><ArrowLeft size={18} /></button>
          : <KemoIcon name="search" size={19} />}
        <input ref={input} className="command-input" value={query} onChange={e => setQuery(e.target.value)}
          placeholder={slash ? tr('搜索斜杠指令…') : tr('搜索对话操作、指令或页面…')}
          aria-label={slash ? tr('搜索斜杠指令') : tr('搜索快捷指令')} />
        <button className="icon-btn" aria-label={tr('关闭')} onClick={onClose}><X size={16} /></button>
      </div>
      <div key={String(slash)} className="command-list">
        {slash ? <>
          <div className="command-reference-head"><Slash size={20} /><span><strong>{tr('斜杠指令参考')}</strong><small>{tr('CLI 与外部消息链路使用的“/”指令')}</small></span></div>
          {commands.map(c => <article className="command-slash-card" key={c.command}><code>{c.command}</code><span>{tr(c.description)}</span></article>)}
        </> : <>
          {!!actions.length && <section className="command-section">
            <h3>{tr('对话操作')}</h3>
            {actions.map(c => <button className={'command-item ' + (c.tone || '')} type="button" key={c.id}
              disabled={running || !inChat || (!ready && c.id !== 'new')} onClick={() => run(c.action)}>
              <KemoIcon name={c.icon} size={18} /><span><strong>{tr(c.label)}</strong><small>{!inChat ? tr('请先进入对话页面') : tr(c.detail)}</small></span>
            </button>)}
          </section>}
          {!!sessions.length && <section className="command-section">
            <h3>{tr('最近对话')}</h3>
            {sessions.map(s => <button className="command-item" key={s.session_id} disabled={switching} onClick={() => run(() => onSession(s.session_id))}>
              <KemoIcon name="chat" /><span><strong>{sessionDisplayName(s)}</strong><small>#{s.session_id.slice(-8)}</small></span>
            </button>)}
          </section>}
          {!!pages.length && <section className="command-section">
            <h3>{tr('侧边栏功能')}</h3>
            {pages.map(c => <button className="command-item" key={c.path} onClick={() => run(() => onNavigate(c.path))}>
              <KemoIcon name={c.path === '/store' ? 'package' : c.path.slice(1)} size={18} /><span><strong>{c.label}</strong><small>{c.detail}</small></span>
            </button>)}
          </section>}
          {reference && <section className="command-section"><h3>{tr('查看指令')}</h3>
            <button className="command-item command-reference-entry" type="button" onClick={() => changeMode(true)}><Slash size={18} />
              <span><strong>{tr('查看斜杠指令')}</strong><small>{tr('浏览 CLI 与外部消息链路使用的“/”指令')}</small></span>
            </button>
          </section>}
        </>}
        {empty && <div className="command-empty" role="status">{tr(slash ? '没有匹配的斜杠指令' : '没有匹配的快捷指令')}
          <button className="btn btn-ghost" onClick={() => { setQuery(''); input.current?.focus() }}>{tr('清除筛选')}</button>
        </div>}
      </div>
    </div>
  </div>
}
