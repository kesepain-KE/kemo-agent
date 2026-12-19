import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Expand, Maximize, Minus, Plus, X } from 'lucide-react'
import { t, useLanguage } from '../../i18n'
import { randomUUID } from '../../randomId'
import styles from './MermaidDiagram.module.css'

let mermaidReady = false
let mermaidModule: Promise<typeof import('mermaid')> | null = null

async function getMermaid() {
  mermaidModule ||= import('mermaid')
  const instance = (await mermaidModule).default
  if (!mermaidReady) {
    instance.initialize({
      startOnLoad: false,
      theme: 'dark',
      securityLevel: 'sandbox',
    })
    mermaidReady = true
  }
  return instance
}

type Diagram = { src: string; width: number; height: number }

// Mermaid's sandbox sets the iframe height in unscaled SVG units. Read only
// the root geometry; never insert chart markup into the application document.
function sandboxDiagram(markup: string): Diagram {
  const prefix = 'data:text/html;charset=UTF-8;base64,'
  const src = markup.match(/<iframe\b[^>]*\bsrc="([^"]+)"/i)?.[1]
  if (!src?.startsWith(prefix)) throw new Error('Invalid Mermaid sandbox')
  const bytes = atob(src.slice(prefix.length))
  const root = bytes.match(/<svg\b[^>]*>/i)?.[0]
  const box = root?.match(/\bviewBox="([^"]+)"/i)?.[1].trim().split(/[\s,]+/).map(Number)
  if (!box || box.length !== 4 || !box.every(Number.isFinite) || box[2] <= 0 || box[3] <= 0) {
    throw new Error('Invalid Mermaid viewBox')
  }
  // Override Mermaid's intrinsic max-width so enlarging still renders vector text.
  const css = '<style>body{margin:0;overflow:hidden}body>svg{display:block;width:100%!important;max-width:none!important;height:auto!important}</style>'
  return { src: prefix + btoa(css + bytes), width: box[2], height: box[3] }
}

function ChartFrame({ diagram }: { diagram: Diagram }) {
  return <iframe sandbox="" title="Mermaid" tabIndex={-1} aria-hidden="true" src={diagram.src}
    style={{ aspectRatio: diagram.width + ' / ' + diagram.height }} />
}

function DiagramViewer({ diagram, close }: { diagram: Diagram; close: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const viewport = useRef<HTMLDivElement>(null)
  const [zoom, setZoom] = useState<number | null>(1)
  const drag = useRef<{ x: number; y: number } | null>(null)
  const center = useRef<{ x: number; y: number } | null>(null)

  useLayoutEffect(() => {
    const modal = dialog.current!
    modal.showModal()
    return () => modal.close()
  }, [])

  useLayoutEffect(() => {
    const area = viewport.current!
    if (!center.current) return
    area.scrollLeft = center.current.x * area.scrollWidth - area.clientWidth / 2
    area.scrollTop = center.current.y * area.scrollHeight - area.clientHeight / 2
    center.current = null
  }, [zoom])

  const scale = (factor: number) => {
    const area = viewport.current!
    const current = zoom ?? Math.min(area.clientWidth / diagram.width, area.clientHeight / diagram.height)
    center.current = {
      x: (area.scrollLeft + area.clientWidth / 2) / area.scrollWidth,
      y: (area.scrollTop + area.clientHeight / 2) / area.scrollHeight,
    }
    setZoom(Math.min(4, Math.max(.05, current * factor)))
  }
  return createPortal(<dialog className={styles.dialog} ref={dialog} aria-label={t('放大预览')}
    onCancel={close} onClick={event => { if (event.target === event.currentTarget) close() }}>
    <div className={styles.tools}>
      <button type="button" disabled={zoom === .05} title={t('缩小图表')} onClick={() => scale(.8)}><Minus size={17} /></button>
      <button type="button" title={t('原始大小')} onClick={() => setZoom(1)}>{zoom === null ? t('适应窗口') : Math.round(zoom * 100) + '%'}</button>
      <button type="button" disabled={zoom === 4} title={t('放大图表')} onClick={() => scale(1.25)}><Plus size={17} /></button>
      <button type="button" title={t('适应窗口')} onClick={() => setZoom(null)}><Maximize size={16} /></button>
      <button type="button" title={t('关闭预览')} onClick={close}><X size={18} /></button>
    </div>
    <div ref={viewport} className={styles.viewport} tabIndex={0}
      onPointerDown={event => {
        if (event.pointerType !== 'mouse' || event.button !== 0) return
        const area = event.currentTarget
        if (event.nativeEvent.offsetX >= area.clientWidth || event.nativeEvent.offsetY >= area.clientHeight) return
        area.setPointerCapture(event.pointerId)
        drag.current = { x: event.clientX + area.scrollLeft, y: event.clientY + area.scrollTop }
      }}
      onPointerMove={event => {
        if (!drag.current) return
        event.currentTarget.scrollLeft = drag.current.x - event.clientX
        event.currentTarget.scrollTop = drag.current.y - event.clientY
      }}
      onLostPointerCapture={() => { drag.current = null }}>
      <div style={{ width: zoom === null ? 'min(100cqw, ' + (100 * diagram.width / diagram.height) + 'cqh)' : diagram.width * zoom }}>
        <ChartFrame diagram={diagram} />
      </div>
    </div>
  </dialog>, document.body)
}

export function MermaidDiagram({ chart }: { chart: string }) {
  useLanguage()
  const [diagram, setDiagram] = useState<Diagram>()
  const [error, setError] = useState('')
  const [expanded, setExpanded] = useState(false)

  useEffect(() => {
    let active = true
    setDiagram(undefined)
    setError('')
    setExpanded(false)
    void getMermaid()
      .then(instance => instance.render('mermaid-' + randomUUID(), chart))
      .then(result => { if (active) setDiagram(sandboxDiagram(result.svg)) })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : String(reason))
      })
    return () => { active = false }
  }, [chart])

  if (error) return <pre className={styles.mermaidError}>{t('Mermaid 渲染失败')}：{error}</pre>
  if (!diagram) return <div className={styles.mermaidLoading}>{t('正在渲染图表…')}</div>
  return <>
    <div className={styles.mermaid}>
      <span style={{ width: diagram.width, maxWidth: 'min(100%, ' + (65 * diagram.width / diagram.height) + 'dvh)' }}>
        <ChartFrame diagram={diagram} />
      </span>
      <button type="button" className={styles.expand} aria-label={t('放大预览') + ' · Mermaid'}
        title={t('放大预览')} aria-haspopup="dialog" onClick={() => setExpanded(true)}>
        <Expand size={16} />
      </button>
    </div>
    {expanded && <DiagramViewer diagram={diagram} close={() => setExpanded(false)} />}
  </>
}
