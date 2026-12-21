import { SaveButton } from '../components/SaveButton'
import { Fragment, useContext, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type KeyboardEvent, type MouseEvent, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import * as api from '../api/client'
import { t as tr } from '../i18n'
import { ReferenceIcon as Icon } from '../components/KemoIcon'
import type { KnowledgeDocumentSummary, KnowledgeResponse } from '../types/api'
import { canPasteKnowledge, isCutEntry, isWithin, pasteKnowledgeClipboard, useKnowledgeClipboard, type KnowledgeEntryRef, type KnowledgeScope } from '../store/knowledgeClipboard'
import { chooseFile, copyText, fmtBytes, fmtRelative, mutate, Overlay, refreshPage } from './shared.js'
import { KnowledgeFilePreview, isEditableKnowledgeDocument } from './KnowledgeFilePreview'
import { fileKind } from './FilePreview'
import { DocumentLinksContext, type WorkspaceFile } from '../components/workspace/workspaceFileLink'
import { Doc, Empty, PageHead, SearchBox } from './PageParts'
import { FolderDraft, KnowledgeMenu, Separator } from './KnowledgeControls'
import { joinPath, openKnowledgeZoom, parentPath, pathDialog, SCOPE_LABEL } from './knowledgeDialogs.js'

type Entry = KnowledgeEntryRef & { root?: boolean; document?: KnowledgeDocumentSummary; absolute?: string; label?: string }
const id = (entry: KnowledgeEntryRef) => entry.scope + ':' + entry.relative_path
function entryIcon(entry: Entry) {
  if (entry.kind === 'directory') return 'folder'
  const kind = fileKind({ name: entry.name, extension: '' })
  return kind === 'document' || kind === 'text' ? 'fileText' : kind
}
function scopeOf(value: string): KnowledgeScope {
  if (value === 'user' || value === 'global' || value === 'shared') return value
  throw new Error(tr('未知知识库层级'))
}
function inventory(data: KnowledgeResponse) {
  const roots: Entry[] = data.roots.map(r => ({ kind: 'directory', scope: scopeOf(r.scope), name: SCOPE_LABEL[r.scope], relative_path: '', root: true, absolute: r.absolute_path, label: r.relative_path }))
  const entries: Entry[] = data.directories.map(d => ({ ...d, scope: scopeOf(d.scope), kind: 'directory' }))
  for (const doc of data.documents) entries.push({ scope: scopeOf(doc.scope), relative_path: doc.relative_path, kind: 'file', name: doc.relative_path.split('/').at(-1)!, document: doc })
  const byId = new Map([...roots, ...entries].map(e => [id(e), e]))
  const children = new Map<string, Entry[]>()
  for (const entry of entries) {
    const parent = entry.scope + ':' + parentPath(entry.relative_path)
    if (!children.has(parent)) children.set(parent, [])
    children.get(parent)!.push(entry)
  }
  for (const group of children.values()) group.sort((a,b) => Number(a.kind === 'file') - Number(b.kind === 'file') || a.name.localeCompare(b.name))
  return { roots, entries, byId, children }
}

type Editor = { draft: string; saved: string; editing: boolean }
function KnowledgeEditor({ user, file, editor, setEditor, close, canLeave }: {
  user: string; file: Entry; editor?: Editor; setEditor: (editor: Editor) => void; close: () => void; canLeave: () => Promise<boolean>
}) {
  const links = useContext(DocumentLinksContext)
  const [requested, request] = useState(false)
  const mounted = useRef(false)
  useLayoutEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])
  const [busy, setBusy] = useState(false)
  const doc = useQuery({ queryKey: ['knowledge-editor', user, file.scope, file.relative_path], enabled: requested, staleTime: 0, gcTime: 0, retry: false,
    queryFn: ({ signal }) => api.getKnowledgeDocument(user, file.scope, file.relative_path, signal), refetchOnWindowFocus: false })
  useLayoutEffect(() => {
    if (requested && doc.isSuccess && !doc.isFetching && !editor) {
      request(false)
      setEditor({ draft: doc.data.content, saved: doc.data.content, editing: true })
    }
  }, [requested, doc.data, doc.isFetching, doc.isSuccess, editor, setEditor])
  if (!requested && !editor) return <div className="knowledge-file-preview-host"><KnowledgeFilePreview document={file.document!} user={user} onClose={close}
    onEdit={() => { if (isEditableKnowledgeDocument(file.relative_path)) request(true) }} /></div>
  if (!editor) return doc.error ? <div role="alert">{doc.error.message}<button className="btn btn-outline" onClick={() => void doc.refetch()}>{tr('重试')}</button></div> : <Empty title={tr('正在加载知识文件')} />
  const { draft, saved, editing } = editor
  return <><div className="knowledge-panel-head"><div className="knowledge-preview-title"><strong title={file.name}>{file.name}</strong><small title={file.relative_path}>{SCOPE_LABEL[file.scope]} / {file.relative_path}</small></div>
    <button className="icon-btn" aria-label={tr('放大预览')} onClick={() => openKnowledgeZoom(file, draft, links)}><Icon name="maximize" /></button></div>
    <div className="knowledge-preview-toolbar"><div className="segments">{[false,true].map(value => <button key={String(value)} className={'segment' + (editing === value ? ' is-active' : '')}
      aria-pressed={editing === value} onClick={() => setEditor({ ...editor, editing: value })}>{tr(value ? '编辑' : '预览')}</button>)}</div><span className="knowledge-file-meta">{fmtBytes(new TextEncoder().encode(draft).length)}</span></div>
    {editing ? <textarea className="textarea mono editor-md knowledge-document-editor" aria-label={tr('知识文件内容')} spellCheck={false} value={draft} disabled={busy} onChange={e => setEditor({ ...editor, draft: e.target.value })} /> :
      <div className="knowledge-document-preview"><Doc content={draft} /></div>}
    <div className="knowledge-preview-foot"><span className="knowledge-unsaved" hidden={draft === saved}>{tr('有未保存修改')}</span><div className="spacer" />
      <button className="btn btn-ghost btn-sm" disabled={busy} onClick={async () => {
        if (!await canLeave()) return
        setBusy(true)
        try {
          const result = await doc.refetch()
          if (mounted.current && result.isSuccess) setEditor({ editing, draft: result.data.content, saved: result.data.content })
        } finally { setBusy(false) }
      }}>{tr('撤销')}</button>
      <SaveButton size="small" label={tr('保存')} disabled={busy} onSave={async () => {
        setBusy(true)
        try { return await mutate(() => api.putKnowledgeDocument(user, file.scope, file.relative_path, draft), tr('知识文件已保存'), () => { if (mounted.current) setEditor({ ...editor, saved: draft }) }) }
        finally { setBusy(false) }
      }} /></div>{doc.error && <div role="alert">{doc.error.message}</div>}</>
}

export function KnowledgeView({ user, data }: { user: string; data: KnowledgeResponse }) {
  const { roots, entries, byId, children } = useMemo(() => inventory(data), [data])
  const [directoryId, setDirectory] = useState('')
  const [selected, select] = useState('')
  const [reloadRevision, setReloadRevision] = useState(0)
  const [editor, setEditor] = useState<Editor>()
  const [expanded, expand] = useState(new Set<string>())
  const [marked, mark] = useState(new Set<string>())
  const [query, search] = useState('')
  const [folder, setFolder] = useState('')
  const [menu, setMenu] = useState<{ entry: Entry; x: number; y: number }>()
  const anchor = useRef('')
  const focused = useRef('')
  const tree = useRef<HTMLElement>(null)
  const list = useRef<HTMLDivElement>(null)
  const active = useRef(false)
  const store = useKnowledgeClipboard()
  const clipboard = store.clipboard?.user === user ? store.clipboard : null
  const directory = byId.get(directoryId)
  const file = byId.get(selected)
  useLayoutEffect(() => {
    active.current = true
    useKnowledgeClipboard.getState().activateUser(user)
    return () => { active.current = false }
  }, [user])
  const matches = (entry: Entry) => (entry.name + ' ' + entry.relative_path).toLocaleLowerCase().includes(query.toLocaleLowerCase())
  const inside = (dir: Entry, entry: Entry) => entry.scope === dir.scope && (!dir.relative_path || entry.relative_path.startsWith(dir.relative_path + '/'))
  const branchMatches = (entry: Entry) => matches(entry) || entry.kind === 'directory' && entries.some(item => inside(entry, item) && matches(item))
  const rows = !directory ? roots.filter(branchMatches) : query ? entries.filter(e => inside(directory, e) && matches(e)) : children.get(directoryId) ?? []
  const target = (e: Entry) => e.kind === 'directory' ? e : byId.get(e.scope + ':' + parentPath(e.relative_path))!
  const canLeave = async () => (!editor || editor.draft === editor.saved || await Overlay.confirm({ title: tr('放弃未保存的修改？'),
    description: tr('离开后将丢弃当前文件的未保存修改。'), confirmLabel: tr('放弃修改') })) && active.current
  function showDirectory(scope: string, path: string, open = true) {
    setDirectory(scope + ':' + path); setFolder(''); setMenu(undefined)
    expand(old => {
      const next = new Set(old)
      next.add(scope + ':')
      const parts = path.split('/').filter(Boolean)
      parts.forEach((_, i) => next.add(scope + ':' + parts.slice(0,i + 1).join('/')))
      if (!open) next.delete(scope + ':' + path)
      return next
    })
  }
  async function browse(entry: Entry, open = true) {
    if (!await canLeave()) return false
    const dir = target(entry)
    showDirectory(dir.scope, dir.relative_path, open)
    focused.current = id(entry); mark(new Set(entry.kind === 'file' ? [id(entry)] : []))
    if (entry.kind === 'file') { select(id(entry)); setEditor(undefined) }
    else if (editor) setEditor({ ...editor, draft: editor.saved })
    return true
  }
  function openLink(link: WorkspaceFile) {
    if (link.area !== 'knowledge') return false
    const entry = byId.get(link.scope + ':' + link.path)
    if (!entry?.document) return false
    void browse(entry).then(opened => { if (opened) search('') })
    return true
  }
  function copy(entry: Entry, action: 'copy' | 'move') {
    if (entry.root || store.pending) return
    store.setClipboard(user, marked.has(id(entry)) ? entries.filter(item => marked.has(id(item))) : [entry], action)
  }
  async function paste(dir: Entry) {
    if (store.pending || !clipboard || !canPasteKnowledge(clipboard, dir) || !await canLeave()) return
    let done: Awaited<ReturnType<typeof pasteKnowledgeClipboard>> = []
    await mutate(async () => {
      try { done = await pasteKnowledgeClipboard(user, dir) }
      catch (error) { if (active.current) await refreshPage(); throw error }
    }, tr(clipboard.action === 'copy' ? '知识条目已复制' : '知识条目已移动'), () => {
      showDirectory(dir.scope, dir.relative_path); mark(new Set(done.map(item => item.scope + ':' + item.path)))
      const moved = file && clipboard.action === 'move' && done.find(item => item.source.scope === file.scope && isWithin(file.relative_path, item.source.relative_path))
      if (moved && file) select(moved.scope + ':' + moved.path + file.relative_path.slice(moved.source.relative_path.length))
      setEditor(undefined)
    })
  }
  function shortcut(e: KeyboardEvent, menuEntry?: Entry) {
    const el = e.target as HTMLElement
    if (el.closest('input,textarea,select,[contenteditable=true]') || !(e.ctrlKey || e.metaKey) || store.pending) return
    const command = e.key.toLowerCase()
    if (command === 'a' && !menuEntry && directory && list.current?.contains(el)) {
      e.preventDefault(); mark(new Set(rows.map(id))); list.current.focus(); return
    }
    const key = el.closest<HTMLElement>('[data-entry]')?.dataset.entry || (list.current?.contains(el) && marked.size ? Array.from(marked)[0] : focused.current)
    const entry = menuEntry ?? byId.get(key)
    if ((command === 'c' || command === 'x') && entry && !entry.root) {
      e.preventDefault(); copy(entry, command === 'c' ? 'copy' : 'move'); setMenu(undefined)
    } else if (command === 'v') {
      const dir = menuEntry ? target(menuEntry) : tree.current?.contains(el) && entry ? target(entry) : directory
      if (dir && canPasteKnowledge(clipboard, dir)) { e.preventDefault(); setMenu(undefined); void paste(dir) }
    }
  }
  async function newFolder(entry: Entry) {
    const dir = target(entry)
    if (folder && directoryId === id(dir)) { list.current?.querySelector<HTMLInputElement>('input')?.select(); return }
    if (!await browse(dir)) return
    search('')
    const names = new Set(children.get(id(dir))?.map(item => item.name.toLocaleLowerCase()))
    const base = tr('新建文件夹')
    let name = base
    for (let n = 2; names.has(name.toLocaleLowerCase()); n++) name = base + ' (' + n + ')'
    setFolder(name)
  }
  function path(entry: Entry, mode: 'file' | 'rename') {
    pathDialog(entry, mode, canLeave, value => {
      if (mode === 'file') select(entry.scope + ':' + value)
      else if (file?.scope === entry.scope && isWithin(file.relative_path, entry.relative_path)) select(entry.scope + ':' + value + file.relative_path.slice(entry.relative_path.length))
      setEditor(undefined); showDirectory(entry.scope, parentPath(value))
    })
  }
  async function remove(entry: Entry) {
    if (!await canLeave()) return
    const dir = entry.kind === 'directory'
    if (!await Overlay.confirm({ title: tr(dir ? '删除此文件夹？' : '删除此知识文件'), description: tr(dir ? '将永久删除此文件夹及其全部内容。' : '文件将被永久删除，相关索引也会失效。'),
      detail: SCOPE_LABEL[entry.scope] + ' / ' + entry.relative_path, confirmLabel: tr('删除'), tone: 'danger' }) || !active.current) return
    await mutate(() => api.deleteKnowledgeEntry(user, entry.scope, entry.relative_path), tr('知识条目已删除'), () => {
      store.discard(entry.scope, entry.relative_path)
      if (file?.scope === entry.scope && isWithin(file.relative_path, entry.relative_path)) select('')
      setEditor(undefined); showDirectory(entry.scope, parentPath(entry.relative_path))
    })
  }
  function showMenu(e: MouseEvent | KeyboardEvent, entry: Entry) {
    e.stopPropagation(); e.preventDefault()
    const rect = e.currentTarget.getBoundingClientRect()
    focused.current = id(entry)
    if (!entry.root && (!list.current?.contains(e.currentTarget) || !marked.has(id(entry)))) mark(new Set([id(entry)]))
    const point = e.type === 'contextmenu' && 'clientX' in e ? { x: e.clientX, y: e.clientY } : { x: rect.left, y: rect.bottom }
    setMenu({ entry, ...point })
  }
  function renderMenu(entry: Entry, x: number, y: number) {
    const root = roots.find(r => r.scope === entry.scope)!
    const base = root.absolute!
    const separator = base.includes('\\') ? '\\' : '/'
    const absolute = [base.replace(/[\\/]$/, ''), ...entry.relative_path.split('/').filter(Boolean)].join(separator)
    return <KnowledgeMenu x={x} y={y} close={restore => {
      setMenu(undefined)
      if (restore) tree.current?.querySelector<HTMLElement>('[data-entry="' + CSS.escape(id(entry)) + '"]')?.focus()
    }} shortcut={e => shortcut(e, entry)} actions={[
      ['重命名', 'penLine', () => path(entry, 'rename'), entry.root], ['删除', 'trash', () => void remove(entry), entry.root],
      ['复制', 'copy', () => copy(entry, 'copy'), entry.root || store.pending], ['剪切', 'cut', () => copy(entry, 'move'), entry.root || store.pending],
      ['粘贴', 'paste', () => void paste(target(entry)), store.pending || !canPasteKnowledge(clipboard, target(entry))],
      ['复制相对路径', 'link', () => void copyText(joinPath(root.label!, entry.relative_path))], ['复制绝对路径', 'link', () => void copyText(absolute)],
      ['新建文件', 'fileText', () => path(entry, 'file')], ['新建文件夹', 'folder', () => void newFolder(entry), store.pending],
    ]} />
  }
  function branch(entry: Entry, depth: number): ReactNode {
    if (query && !branchMatches(entry)) return null
    const key = id(entry)
    const dir = entry.kind === 'directory'
    const open = dir && (expanded.has(key) || Boolean(query))
    const current = dir ? directoryId === key : selected === key
    return <div key={key} className="knowledge-tree-branch"><div role="treeitem" tabIndex={0} data-entry={key} aria-level={depth+1} aria-expanded={dir ? open : undefined}
      aria-selected={current} aria-label={entry.name} title={entry.relative_path || entry.absolute} style={{ '--tree-depth': depth } as CSSProperties}
      className={'knowledge-tree-row' + (current ? ' is-active' : '') + (isCutEntry(clipboard, entry) ? ' is-cut' : '')}
      onClick={() => void browse(entry, !open)} onContextMenu={e => showMenu(e, entry)} onKeyDown={e => {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); void browse(entry, !open) }
        if (e.key === 'ContextMenu' || e.shiftKey && e.key === 'F10') showMenu(e, entry)
        if (dir && ['ArrowLeft','ArrowRight'].includes(e.key)) {
          e.preventDefault(); const set = new Set(expanded)
          if (e.key === 'ArrowLeft') set.delete(key); else set.add(key)
          expand(set)
        }
        if (['ArrowDown','ArrowUp','Home','End'].includes(e.key)) {
          e.preventDefault()
          const nodes = Array.from(tree.current!.querySelectorAll<HTMLElement>('[role=treeitem]'))
          nodes[e.key === 'Home' ? 0 : e.key === 'End' ? nodes.length - 1 : nodes.indexOf(e.currentTarget) + (e.key === 'ArrowUp' ? -1 : 1)]?.focus()
        }
      }}><span className="knowledge-tree-toggle" aria-hidden="true">{dir && <Icon name={open ? 'chevronDown' : 'chevronRight'} small />}</span>
      <span className="knowledge-entry-icon"><Icon name={entryIcon(entry)} small /></span><span className="knowledge-entry-name">{entry.name}</span></div>
      {open && <div role="group">{children.get(key)?.map(item => branch(item, depth + 1))}</div>}</div>
  }
  function click(e: MouseEvent, entry: Entry) {
    const key = id(entry)
    focused.current = key
    if (!entry.root && (e.ctrlKey || e.metaKey || e.shiftKey)) {
      const start = rows.findIndex(row => id(row) === anchor.current)
      const end = rows.indexOf(entry)
      if (e.shiftKey && start >= 0) mark(new Set(rows.slice(Math.min(start,end), Math.max(start,end)+1).map(id)))
      else {
        const set = new Set(marked)
        if (set.has(key)) set.delete(key); else set.add(key)
        anchor.current = key; mark(set)
      }
    } else { anchor.current = key; void browse(entry) }
  }
  async function upload() {
    const dir = directory || roots[0]
    if (!dir || !await canLeave()) return
    chooseFile('', 80, async upload => {
      const path = joinPath(dir.relative_path, upload.name)
      if (byId.has(dir.scope + ':' + path) && !await Overlay.confirm({ title: tr('覆盖已有文件？'), detail: path, confirmLabel: tr('覆盖') })) return
      if (active.current) await mutate(() => api.uploadKnowledgeFile(user, dir.scope, path, upload), tr('知识文件已导入'), () => setEditor(undefined))
    })
  }
  const parts = directory?.relative_path.split('/').filter(Boolean) ?? []
  return <><PageHead title={tr('知识库')}><SearchBox placeholder={tr('按名称或路径搜索…')} value={query} update={q => { search(q); setFolder('') }} />
    <button className="btn btn-outline" onClick={async () => {
      if (!await canLeave()) return
      setEditor(undefined)
      setReloadRevision(value => value + 1)
      void refreshPage('read')
    }}><Icon name="refresh" small />{tr('重新读取')}</button>
    <button className="btn btn-outline" onClick={() => void upload()}><Icon name="upload" small />{tr('导入文件')}</button>
    <button className="btn btn-primary" disabled={!roots.length} onClick={e => showMenu(e, directory || roots[0])}><Icon name="plus" small />{tr('新建')}</button></PageHead>
    <div className="knowledge-clipboard-status" role="status" hidden={!clipboard}>{clipboard && <><span>{tr(clipboard.action === 'copy' ? '待粘贴副本：{name}' : '待移动：{name}', {
      name: clipboard.entries.length === 1 ? clipboard.entries[0].name : tr('{count} 个条目', { count: clipboard.entries.length }) })}</span>
      <button className="icon-btn" aria-label={tr('取消知识条目操作')} onClick={store.clear}><Icon name="close" small /></button></>}</div>
    <div className={'knowledge-workspace' + (folder ? ' is-creating-directory' : '')}>
      <aside className="knowledge-tree-panel"><div className="knowledge-panel-head"><strong>{tr('知识目录')}</strong></div>
        <nav className="knowledge-tree" ref={tree} role="tree" aria-label={tr('知识目录')} onKeyDown={e => shortcut(e)}>{roots.map(root => branch(root,0))}</nav></aside>
      <Separator index={0} /><section className="knowledge-directory-panel" onKeyDown={e => shortcut(e)}>
        <div className="knowledge-panel-head"><div className="knowledge-breadcrumb"><button className="btn btn-ghost btn-sm" onClick={async () => {
          if (await canLeave()) { setDirectory(''); setFolder(''); setEditor(undefined) }
        }}>{tr('全部')}</button>{directory && [SCOPE_LABEL[directory.scope], ...parts].map((part, i) => {
          const dir = byId.get(directory.scope + ':' + parts.slice(0,i).join('/'))
          return <Fragment key={i}><span>/</span><button className="btn btn-ghost btn-sm" onClick={() => dir && void browse(dir)}>{part}</button></Fragment>
        })}</div>{directory && <button className="icon-btn" aria-label={tr('目录操作')} onClick={e => showMenu(e,directory)}><Icon name="moreH" /></button>}</div>
        <div ref={list} className="knowledge-directory-list" role="listbox" tabIndex={0} aria-multiselectable="true" aria-label={tr('当前目录')} onContextMenu={e => directory && showMenu(e,directory)}>
          {folder && directory && <FolderDraft user={user} initial={folder} directory={directory} close={path => {
            setFolder(''); if (path) { focused.current = directory.scope + ':' + path; mark(new Set([focused.current])) } else list.current?.focus()
          }} />}
          {rows.map(entry => <div key={id(entry)} className={'knowledge-directory-entry' + (marked.has(id(entry)) ? ' is-selected' : '') + (isCutEntry(clipboard, entry) ? ' is-cut' : '')}
            role="option" aria-selected={marked.has(id(entry))} aria-label={entry.name} tabIndex={-1} data-entry={id(entry)} onContextMenu={e => showMenu(e,entry)}>
            <button className="knowledge-entry-open" onClick={e => click(e, entry)}><span className="knowledge-entry-icon"><Icon name={entryIcon(entry)} /></span>
              <span className="knowledge-entry-copy"><strong title={entry.name}>{entry.name}</strong><small>{entry.root ? entry.label : entry.document ? fmtBytes(entry.document.size) + ' · ' + fmtRelative(entry.document.updated_at * 1000) : tr('文件夹')}</small></span></button>
            <button className="icon-btn" title={tr('更多操作')} aria-label={tr('操作 {name}', { name: entry.name })} onClick={e => showMenu(e,entry)}><Icon name="moreH" small /></button></div>)}
          {!folder && !rows.length && <Empty title={tr(query ? '没有匹配的知识文件' : '此文件夹为空')} icon="folder"
            action={query ? <button className="btn btn-outline" onClick={() => search('')}>{tr('清除筛选')}</button>
              : <button className="btn btn-outline" onClick={() => void upload()}>{tr('导入文件')} +</button>} />}</div></section>
      <Separator index={1} /><section className="knowledge-preview-panel" aria-label={tr('知识文件预览')}>
        {file?.document ? <DocumentLinksContext.Provider value={{
          user, base: { area: 'knowledge', scope: file.scope, path: file.relative_path }, onOpen: openLink,
        }}>
          <KnowledgeEditor key={`${selected}:${reloadRevision}`} file={file} user={user} editor={editor} setEditor={setEditor} canLeave={canLeave} close={() => { select(''); setEditor(undefined) }} />
        </DocumentLinksContext.Provider> :
          <Empty title={tr('选择知识文件')} desc="从目录中选择文件，在此预览或编辑。" icon="book" />}</section></div>
    {menu && renderMenu(menu.entry, menu.x, menu.y)}</>
}
