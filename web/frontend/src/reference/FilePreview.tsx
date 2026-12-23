import { useSpatialPanel } from '../hooks/useSpatialPanel'
import { t as tr, useLanguage } from '../i18n'
import { lazy, Suspense, useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import type { FileListEntry } from '../types/api'
import { RenderBoundary } from '../components/RenderBoundary'
import { DocumentMarkdown } from '../components/DocumentMarkdown'
import { formatBytes, formatDateTime } from '../components/ModuleUi'
import { copyText } from '../utils/clipboard'
import { OFFICE, fileExtension, fileKind } from '../utils/fileKind'
import { DocumentLinksContext, workspaceFileSource, type WorkspaceSource } from '../components/workspace/workspaceFileLink'
import { ReferenceIcon } from '../components/KemoIcon'
import { toast } from './runtime.js'

export type FileArea = 'file_upload' | 'download' | 'tmp'
const PdfDocumentPreview = lazy(() => import('./PdfDocumentPreview'))
export { fileExtension, fileKind } from '../utils/fileKind'

function textDocument(text: string, ext: string) {
  if (ext === 'md' || ext === 'markdown') return text
  let body = text
  if (ext === 'json') {
    try { body = JSON.stringify(JSON.parse(text), null, 2) } catch { /* Invalid JSON remains visible verbatim. */ }
  }
  let fenceLength = 3
  for (const match of body.matchAll(/`+/g)) fenceLength = Math.max(fenceLength, match[0].length + 1)
  const fence = '`'.repeat(fenceLength)
  const language = ({ txt: 'text', log: 'text', py: 'python', js: 'javascript', ts: 'typescript',
    sh: 'bash', ps1: 'powershell', yml: 'yaml', csv: 'text', tsv: 'text', markdown: 'markdown' } as Record<string, string>)[ext] || ext
  return `${fence}${language}\n${body}\n${fence}`
}

/** One bounded fetch shared by the inline and expanded preview; no third-party viewers. */
export function FilePreview({ file, user, area = 'file_upload', source, toolbar, onClose, active = true }: {
  file: FileListEntry; user: string; area?: FileArea; onClose: () => void; active?: boolean
  source?: WorkspaceSource
  toolbar?: ReactNode
}) {
  useLanguage()
  const ext = fileExtension(file)
  const native = source?.nativeMedia === true
  const media = native && ['mkv', 'avi'].includes(ext) ? 'video' : fileKind(file)
  const parentLinks = useContext(DocumentLinksContext)
  const { previewUrl: url, downloadUrl: download, workspacePath: copyPath, base } =
    source ?? workspaceFileSource(user, { area, path: file.relative_path })
  const [text, setText] = useState<string>()
  const [pdf, setPdf] = useState('')
  const [error, setError] = useState('')
  const [expanded, setExpanded] = useState(false)
  const [retry, setRetry] = useState(0)
  const closeRef = useRef<HTMLButtonElement>(null)
  const enlargeRef = useRef<HTMLButtonElement>(null)
  const origin = useRef<HTMLElement>(null)
  const { layer: dialogRef, visible } = useSpatialPanel<HTMLDivElement>(expanded && active, origin)
  const max = media === 'text' ? 4 * 1024 * 1024 : media === 'image' ? (native ? 20 : 10) * 1024 * 1024
    : media === 'audio' ? 100 * 1024 * 1024 : media === 'video' ? (native ? 1024 : 300) * 1024 * 1024
      : OFFICE.has(ext) ? 32 * 1024 * 1024 : 64 * 1024 * 1024

  useEffect(() => { if (!active) setExpanded(false) }, [active])

  // 知识库等入口会在运行状态更新时重建文件对象，只有来源或文件版本变化才需要重读。
  useEffect(() => {
    const controller = new AbortController()
    let blobUrl = ''
    setError(''); setText(undefined); setPdf('')
    if (file.size > max) {
      setError(`此文件超过预览上限（${formatBytes(max)}），请下载原文件查看。`)
    } else if (media === 'text' || media === 'document') {
      void (async () => {
        const response = await fetch(url, { credentials: 'same-origin', cache: 'no-cache', signal: controller.signal })
        if (!response.ok) {
          let message = `预览失败（HTTP ${response.status}）`
          try { message = (await response.json()).error?.message || message } catch { /* Non-JSON error. */ }
          throw new Error(message)
        }
        const limit = media === 'text' ? max : 64 * 1024 * 1024
        const reader = response.body?.getReader()
        if (!reader) throw new Error('预览响应没有文件内容')
        const chunks: Uint8Array<ArrayBuffer>[] = []
        let size = 0
        while (true) {
          const chunk = await reader.read()
          if (chunk.done) break
          size += chunk.value.length
          if (size > limit) { await reader.cancel(); throw new Error('预览内容过大，请下载原文件查看') }
          chunks.push(new Uint8Array(chunk.value))
        }
        if (controller.signal.aborted) return
        const blob = new Blob(chunks, { type: media === 'text' ? 'text/plain' : 'application/pdf' })
        if (media === 'text') {
          const value = await blob.text()
          if (!controller.signal.aborted) setText(value)
        }
        else {
          if (!(await blob.slice(0, 5).text()).startsWith('%PDF-')) throw new Error('服务未返回有效 PDF 预览')
          if (controller.signal.aborted) return
          blobUrl = URL.createObjectURL(blob)
          setPdf(blobUrl)
        }
      })().catch(cause => { if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : '预览失败') })
    }
    return () => { controller.abort(); if (blobUrl) URL.revokeObjectURL(blobUrl) }
  }, [url, file.relative_path, file.updated_at, file.size, media, max, retry])

  useEffect(() => {
    if (!expanded) return
    const previous = document.activeElement as HTMLElement | null
    closeRef.current?.focus()
    const key = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { event.stopPropagation(); setExpanded(false) }
      if (event.key !== 'Tab') return
      const controls = [...(dialogRef.current?.querySelectorAll<HTMLElement>('button:not([disabled]),a[href],iframe,[tabindex="0"]') || [])]
      const first = controls[0], last = controls.at(-1)
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus() }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus() }
    }
    document.addEventListener('keydown', key)
    return () => { document.removeEventListener('keydown', key); previous?.isConnected && previous.focus() }
  }, [expanded, dialogRef])

  const content = () => error ? <div className="empty" role="alert"><ReferenceIcon name="alertTriangle" />
    <div className="empty-title">{tr('无法预览')}</div><div className="empty-desc">{error}</div>
    <button className="btn btn-outline btn-sm" onClick={() => setRetry(retry + 1)}>{tr('重试预览')}</button></div>
    : media === 'image' ? <img key={retry} src={url} alt={file.name} onError={() => setError('图片加载失败或格式不受浏览器支持，请下载查看')} />
      : media === 'audio' ? <div className="file-audio-preview"><ReferenceIcon name="audio" /><audio key={retry} controls preload="metadata" src={url} onError={() => setError('音频加载失败或编码不受浏览器支持，请下载查看')} /></div>
        : media === 'video' ? <video key={retry} controls preload="metadata" src={url} onError={() => setError('视频加载失败或编码不受浏览器支持，请下载查看')} />
          : media === 'document' ? pdf
            ? <Suspense fallback={<div className="reference-loading" role="status"><span className="spinner" />{tr('正在渲染文档…')}</div>}>
              <PdfDocumentPreview url={pdf} name={file.name} /></Suspense>
            : <div className="reference-loading" role="status"><span className="spinner" />{OFFICE.has(ext) ? tr('正在生成文档预览…') : tr('正在读取 PDF…')}</div>
            : media === 'text' ? text !== undefined
              ? <DocumentLinksContext.Provider value={{ user, base, onOpen: target => {
                if (expanded) setExpanded(false)
                return parentLinks?.onOpen?.(target) ?? false
              } }}><DocumentMarkdown content={textDocument(text, ext)} /></DocumentLinksContext.Provider>
              : <div className="reference-loading" role="status"><span className="spinner" />{tr('正在读取文件…')}</div>
              : <div className="empty"><ReferenceIcon name="file" /><div className="empty-title">{tr('此格式暂不支持预览')}</div><div className="empty-desc">{tr('下载后使用本地应用查看。')}</div></div>
  const preview = <RenderBoundary key={JSON.stringify([url, file.updated_at, file.size, retry])}>{content()}</RenderBoundary>
  const footer = <>{copyPath && <button className="btn btn-ghost btn-sm" onClick={() => void copyText(copyPath)
    .then(() => toast('已复制相对路径', { kind: 'success' })).catch(() => toast(tr('复制失败'), { kind: 'error' }))}>
    <ReferenceIcon name="copy" small />{tr('复制路径')}</button>}<div className="spacer" />
    <a className="btn btn-outline btn-sm" href={download} download={file.name}><ReferenceIcon name="download" small />{tr("下载")}</a></>

  return <section ref={origin} className="editor-panel file-detail-panel" aria-label={tr("文件详情")}>
    <div className="editor-head"><div className="reference-entry-copy"><div className="editor-title">{file.name}</div>
      <div className="file-path">{file.relative_path}</div></div>
      <button ref={enlargeRef} className="icon-btn" aria-label={tr("放大预览")} onClick={() => setExpanded(true)}><ReferenceIcon name="maximize" /></button>
      <button className="icon-btn" aria-label={tr('关闭文件详情')} onClick={onClose}><ReferenceIcon name="close" /></button></div>
    <div className="file-detail-meta"><span>{ext.toUpperCase() || 'FILE'}{file.size || file.updated_at ? ' · ' + formatBytes(file.size) : ''}</span><span>{formatDateTime(file.updated_at)}</span></div>
    {toolbar}
    <div className="file-detail-body reference-file-preview">{visible
      ? <div className="empty"><ReferenceIcon name="maximize" /><div className="empty-desc">{tr('正在放大预览')}</div></div> : preview}</div>
    <div className="editor-foot">{footer}</div>
    {visible && createPortal(<div className="overlay overlay-center file-preview-overlay spatial-layer"
      inert={!expanded} aria-hidden={!expanded} role="dialog" aria-modal="true"
      aria-label={tr('预览 {name}', { name: file.name })} ref={dialogRef} onMouseDown={event => { if (event.target === event.currentTarget) setExpanded(false) }}>
      <div className="modal modal-xl"><div className="modal-head"><div className="reference-entry-copy"><div className="modal-title">{file.name}</div>
        <div className="modal-sub">{file.relative_path && `${file.relative_path} · `}{formatBytes(file.size)}</div></div>
        <button ref={closeRef} className="icon-btn" aria-label={tr('关闭放大预览')} onClick={() => setExpanded(false)}><ReferenceIcon name="close" /></button></div>
        <div className="modal-body reference-file-preview">{preview}</div><div className="modal-foot">{footer}</div></div>
    </div>, document.body)}
  </section>
}
