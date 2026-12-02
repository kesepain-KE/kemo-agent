import React, { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import '../reference/styles/index.css'
import { MarkdownMessage } from '../components/Chat/MarkdownMessage'
import { ReasoningTrace, ToolCallCard } from '../components/RunEventCards'
import modelStyles from '../components/ComposerModelSelect.module.css'
import authStyles from '../pages/AuthPage.module.css'

const text = '文字出现时只让新加入的尾部轻轻晕开，已经读过的内容保持稳定。微小的明度变化，让正文和卡片各有自己的位置。'
function Demo() {
  const [count, setCount] = useState(8)
  useEffect(() => {
    const timer = setInterval(() => setCount(value => value >= text.length ? 8 : value + 2), 220)
    return () => clearInterval(timer)
  }, [])
  return <main style={{ maxWidth: 748, margin: '64px auto', padding: '0 24px' }}>
    <h1 className="t-xl">Kemo · 细节与动效</h1>
    <p className="muted" style={{ margin: '12px 0 32px' }}>隔离验收 · 真实生产组件 · 无模型请求</p>
    <section className="prose" style={{ background: 'var(--bg-surface)', padding: 24, borderRadius: 'var(--r-lg)' }}>
      <MarkdownMessage content={text.slice(0, count)} streaming />
    </section>
    <ReasoningTrace item={{ id: 'review', kind: 'reasoning', content: '核对色阶、焦点与动效。长任务的计数使用等宽数字，收起后保留已展开过的工具详情。', streaming: true }} />
    <ToolCallCard item={{ id: 'demo-tool', kind: 'tool', callId: 'demo', name: 'file', arguments: { action: 'read', path: 'tokens.css' }, status: 'running' }} />
    <section style={{ marginTop: 24, display: 'grid', gap: 16 }}>
      <input className="config-field" aria-label="配置字段" placeholder="配置字段 · 双环与键盘 outline" />
      <div className="model-field-shell"><input className="model-field-input" aria-label="模型字段" placeholder="模型字段" /></div>
      <div className="model-select-search"><input aria-label="模型搜索" placeholder="模型搜索" /></div>
      <button className="theme-choice active">当前主题</button>
      <div className={modelStyles.search}><input aria-label="输入坞模型搜索" placeholder="输入坞模型搜索" /></div>
      <label className={authStyles.input}><input aria-label="认证输入" placeholder="认证输入" /></label>
    </section>
    <div style={{ marginTop: 24 }}><MarkdownMessage content={'```python\nprint("你好，Kemo")\n```'} /></div>
    <button className="send-btn" style={{ marginTop: 16 }}>↑</button>
  </main>
}
createRoot(document.getElementById('root')!).render(<Demo />)
