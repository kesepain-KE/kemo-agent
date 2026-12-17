import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { MemoryRouter, Outlet, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Blob as NodeBlob } from 'node:buffer'
import type { ShellOutletContext } from '../components/appShellTypes'
import { ReferencePage } from './ReferencePage'
import { server } from '../test/server'
import { useKnowledgeClipboard } from '../store/knowledgeClipboard'
import { KnowledgeReferenceDrawer } from '../components/KnowledgeReferenceDrawer'

const roots = ['user', 'shared', 'global'].map(scope => ({ scope,
  relative_path: scope === 'user' ? 'users/kesepain/knowledge' : `knowledge/${scope}`,
  absolute_path: `E:/project/${scope}`, active_for_main_agent: true }))
const directories = ['projects', 'projects/design', 'projects/design/drafts', 'empty'].map(relative_path => ({
  scope: 'user', relative_path, name: relative_path.split('/').at(-1)!, updated_at: 1,
})).concat([{ scope: 'shared', relative_path: 'archive', name: 'archive', updated_at: 1 }])
const documents = [
  { scope: 'user', relative_path: 'projects/design/drafts/notes.md', title: '笔记', size: 20, updated_at: 1, active_for_main_agent: true },
  { scope: 'shared', relative_path: 'notes.md', title: '共享笔记', size: 20, updated_at: 1, active_for_main_agent: true },
]
function renderPage(files = documents, folders = directories) {
  server.use(http.get('/api/users/kesepain/knowledge', () => HttpResponse.json({ user: 'kesepain', enabled: true,
    retrieval: { mode: 'index_only', full_index: true }, roots, directories: folders, documents: files,
    summary: { documents: files.length, user_documents: 1, shared_documents: 1, global_documents: 0 }, source_policy: {},
  })))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryDefaults(['knowledge-editor'], { staleTime: 15_000 })
  const view = (chatRunning: boolean) => <QueryClientProvider client={client}><MemoryRouter initialEntries={['/knowledge']}>
    <Routes><Route element={<Outlet context={{ user: 'kesepain', sessionId: 's1', chatRunning } as ShellOutletContext} />}>
      <Route path="*" element={<ReferencePage />} />
    </Route></Routes>
  </MemoryRouter></QueryClientProvider>
  const page = render(view(false))
  return { ...page, updateRun: (running: boolean) => page.rerender(view(running)) }
}
async function openFolder() {
  fireEvent.click(await screen.findByRole('treeitem', { name: '用户' }))
  for (const name of ['projects', 'design', 'drafts']) fireEvent.click(await screen.findByRole('treeitem', { name }))
  await screen.findByRole('treeitem', { name: 'notes.md' })
}

describe('真实路径知识库', () => {
  beforeEach(() => {
    vi.stubGlobal('Blob', NodeBlob)
    useKnowledgeClipboard.setState({ user: '', clipboard: null, pending: false })
  })
  afterEach(() => { document.querySelector('.toast-stack')?.remove(); vi.unstubAllGlobals(); vi.restoreAllMocks() })
  it('分隔线只交换相邻两栏的宽度，保留第三栏并限制最小宽度', async () => {
    renderPage()
    const treeSeparator = await screen.findByRole('separator', { name: '调整知识目录宽度' })
    const listSeparator = screen.getByRole('separator', { name: '调整文件列表宽度' })
    const workspace = document.querySelector('.knowledge-workspace') as HTMLElement
    const initial = [220, 400, 700]
    const panels = workspace.querySelectorAll('.knowledge-tree-panel, .knowledge-directory-panel, .knowledge-preview-panel')
    panels.forEach((panel, index) => {
      vi.spyOn(panel, 'getBoundingClientRect').mockImplementation(() => ({
        width: parseFloat(workspace.style.getPropertyValue(`--knowledge-pane-${index}`)) || initial[index],
      }) as DOMRect)
    })
    const widths = () => initial.map((_, index) => parseFloat(workspace.style.getPropertyValue(`--knowledge-pane-${index}`)))
    fireEvent.keyDown(treeSeparator, { key: 'ArrowRight' })
    expect(widths()).toEqual([230, 390, 700])
    fireEvent.keyDown(listSeparator, { key: 'ArrowLeft' })
    expect(widths()).toEqual([230, 380, 710])
    fireEvent.keyDown(treeSeparator, { key: 'Home' })
    expect(widths()).toEqual([180, 430, 710])
    expect(treeSeparator).toHaveAttribute('aria-valuenow', '180')
    fireEvent.keyDown(listSeparator, { key: 'End' })
    expect(widths()).toEqual([180, 780, 360])
    expect(widths().reduce((sum, value) => sum + value, 0)).toBe(1320)
  })

  it('全部根只有三个入口，展开真实三层路径并保留空目录，不显示分类控件', async () => {
    renderPage()
    const tree = await screen.findByRole('tree', { name: '知识目录' })
    expect(within(tree).getAllByRole('treeitem').map(item => item.getAttribute('aria-label'))).toEqual(['用户', '共享', '全局'])
    const actions = document.querySelector('.knowledge-page .page-head-actions') as HTMLElement
    expect(actions.firstElementChild).toHaveClass('search-box')
    expect(within(actions).getByRole('searchbox')).toBeInTheDocument()
    expect([...actions.querySelectorAll(':scope > button')].map(button => button.textContent?.trim())).toEqual([
      '重新读取', '导入文件', '新建',
    ])
    expect(document.querySelector('.knowledge-toolbar')).toBeNull()
    for (const name of ['全部', '用户', '共享', '全局']) {
      expect([...actions.querySelectorAll('button')].some(button => button.textContent?.trim() === name)).toBe(false)
    }
    expect(within(screen.getByRole('listbox', { name: '当前目录' })).getAllByRole('option')).toHaveLength(3)
    fireEvent.click(within(tree).getByText('用户'))
    await waitFor(() => expect(within(tree).getByRole('treeitem', { name: '用户' })).toHaveAttribute('aria-expanded', 'true'))
    fireEvent.click(within(tree).getByText('用户'))
    await waitFor(() => expect(within(tree).getByRole('treeitem', { name: '用户' })).toHaveAttribute('aria-expanded', 'false'))
    expect(within(tree).queryByRole('treeitem', { name: 'projects' })).not.toBeInTheDocument()
    await openFolder()
    expect(within(tree).getByRole('treeitem', { name: 'notes.md' })).toHaveAttribute('aria-level', '5')
    fireEvent.click(within(tree).getByText('design'))
    await waitFor(() => expect(within(tree).getByRole('treeitem', { name: 'design' })).toHaveAttribute('aria-expanded', 'false'))
    expect(within(tree).queryByRole('treeitem', { name: 'notes.md' })).not.toBeInTheDocument()
    fireEvent.keyDown(within(tree).getByRole('treeitem', { name: 'design' }), { key: 'Enter' })
    await waitFor(() => expect(within(tree).getByRole('treeitem', { name: 'design' })).toHaveAttribute('aria-expanded', 'true'))
    expect(within(tree).getByRole('treeitem', { name: 'notes.md' })).toBeInTheDocument()
    expect(within(tree).getByRole('treeitem', { name: '共享' })).toBeInTheDocument()
    fireEvent.click(within(tree).getByRole('treeitem', { name: 'empty' }))
    expect(await screen.findByText('此文件夹为空')).toBeInTheDocument()
    expect(screen.queryByRole('combobox')).not.toBeInTheDocument()
    expect(document.querySelector('[class*="knowledge-category"]')).toBeNull()
  })

  it('目录与文件右键包含复制、剪切、粘贴，根目录禁用破坏自身的操作', async () => {
    renderPage()
    const root = await screen.findByRole('treeitem', { name: '用户' })
    fireEvent.contextMenu(root)
    let menu = screen.getByRole('menu', { name: '知识条目操作' })
    expect(within(menu).getAllByRole('menuitem').map(item => item.textContent?.trim())).toEqual([
      '重命名', '删除', '复制', '剪切', '粘贴', '复制相对路径', '复制绝对路径', '新建文件', '新建文件夹',
    ])
    for (const name of ['重命名', '删除', '复制', '剪切', '粘贴']) expect(within(menu).getByRole('menuitem', { name })).toBeDisabled()
    await openFolder()
    fireEvent.contextMenu(screen.getByRole('treeitem', { name: 'drafts' }))
    menu = screen.getByRole('menu')
    expect(within(menu).getByRole('menuitem', { name: '剪切' })).toBeEnabled()
    fireEvent.keyDown(menu, { key: 'Escape' })
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
  })

  it('新建文件夹在当前目录原位命名，输入法确认不提交，Enter 创建后选中新目录', async () => {
    const folders = [...directories]
    const requests: Array<{ path: string; body: unknown }> = []
    let finishCreate!: () => void
    const responseGate = new Promise<void>(resolve => { finishCreate = resolve })
    server.use(http.post('/api/users/kesepain/knowledge/user/entry', async ({ request }) => {
      const path = new URL(request.url).searchParams.get('path')!
      requests.push({ path, body: await request.json() })
      await responseGate
      folders.push({ scope: 'user', relative_path: path, name: '任务资料', updated_at: 2 })
      return HttpResponse.json({ created: true })
    }))
    renderPage(documents, folders); await openFolder()
    fireEvent.click(screen.getByRole('button', { name: '新建' }))
    fireEvent.click(screen.getByRole('menuitem', { name: '新建文件夹' }))
    const input = await screen.findByRole('textbox', { name: '文件夹名称' }) as HTMLInputElement
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(input).toHaveFocus()
    expect(input).toHaveValue('新建文件夹')
    expect([input.selectionStart, input.selectionEnd]).toEqual([0, input.value.length])
    fireEvent.input(input, { target: { value: '任务资料' } })
    fireEvent.keyDown(input, { key: 'Enter', isComposing: true })
    expect(requests).toHaveLength(0)
    fireEvent.keyDown(input, { key: 'Enter' })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(requests).toEqual([{ path: 'projects/design/drafts/任务资料', body: { kind: 'directory' } }]))
    expect(screen.getByRole('textbox', { name: '文件夹名称' })).toBeDisabled()
    finishCreate()
    const created = await screen.findByRole('option', { name: '任务资料', selected: true })
    expect(created).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'drafts' })).toBeInTheDocument()
    expect(screen.queryByRole('textbox', { name: '文件夹名称' })).not.toBeInTheDocument()
    expect(requests).toHaveLength(1)
  })

  it('右键选择的父目录决定新建位置，默认名避开重名，Escape 取消不落盘', async () => {
    const create = vi.fn()
    server.use(http.post('/api/users/kesepain/knowledge/user/entry', () => {
      create(); return HttpResponse.json({ created: true })
    }))
    const folders = [...directories, { scope: 'user', relative_path: 'projects/design/新建文件夹', name: '新建文件夹', updated_at: 1 }]
    renderPage(documents, folders); await openFolder()
    fireEvent.contextMenu(screen.getByRole('treeitem', { name: 'design' }))
    fireEvent.click(screen.getByRole('menuitem', { name: '新建文件夹' }))
    const input = await screen.findByRole('textbox', { name: '文件夹名称' })
    expect(input).toHaveValue('新建文件夹 (2)')
    expect(screen.getByRole('option', { name: 'drafts' })).toBeInTheDocument()
    fireEvent.keyDown(input, { key: 'Escape' })
    expect(screen.queryByRole('textbox', { name: '文件夹名称' })).not.toBeInTheDocument()
    expect(screen.getByRole('option', { name: '新建文件夹' })).toBeInTheDocument()
    expect(create).not.toHaveBeenCalled()
  })

  it('拒绝路径输入，重名失败在原位保留名称并支持修改后重新创建', async () => {
    const folders = [...directories]
    const requests: string[] = []
    server.use(http.post('/api/users/kesepain/knowledge/shared/entry', async ({ request }) => {
      const path = new URL(request.url).searchParams.get('path')!
      requests.push(path)
      if (requests.length === 1) return HttpResponse.json({ error: { code: 'conflict', message: '目标已存在：archive/资料' } }, { status: 409 })
      folders.push({ scope: 'shared', relative_path: path, name: '资料二', updated_at: 2 })
      return HttpResponse.json({ created: true })
    }))
    renderPage(documents, folders)
    fireEvent.click(await screen.findByRole('treeitem', { name: '共享' }))
    fireEvent.contextMenu(await screen.findByRole('treeitem', { name: 'archive' }))
    fireEvent.click(screen.getByRole('menuitem', { name: '新建文件夹' }))
    fireEvent.input(await screen.findByRole('textbox', { name: '文件夹名称' }), { target: { value: '../其他目录' } })
    fireEvent.keyDown(screen.getByRole('textbox', { name: '文件夹名称' }), { key: 'Enter' })
    expect(await screen.findByRole('alert')).toHaveTextContent('请输入文件夹名称，不要包含路径')
    expect(requests).toHaveLength(0)
    fireEvent.input(screen.getByRole('textbox', { name: '文件夹名称' }), { target: { value: '资料' } })
    fireEvent.keyDown(screen.getByRole('textbox', { name: '文件夹名称' }), { key: 'Enter' })
    await waitFor(() => expect(screen.getByRole('textbox', { name: '文件夹名称' })).toBeEnabled())
    const input = screen.getByRole('textbox', { name: '文件夹名称' })
    expect(input).toHaveValue('资料')
    expect(input).toHaveAttribute('aria-invalid', 'true')
    expect(within(screen.getByRole('listbox')).getByRole('alert')).toHaveTextContent('目标已存在：archive/资料')
    fireEvent.input(input, { target: { value: '资料二' } })
    fireEvent.click(within(screen.getByRole('listbox')).getByRole('button', { name: '确认' }))
    expect(await screen.findByRole('option', { name: '资料二', selected: true })).toBeInTheDocument()
    expect(requests).toEqual(['archive/资料', 'archive/资料二'])
  })

  it('复制后不发请求，在进入目标目录粘贴时提交 JSON 文件操作', async () => {
    let body: unknown
    let sourcePath: string | null = null
    server.use(http.patch('/api/users/kesepain/knowledge/user/entry', async ({ request }) => {
      sourcePath = new URL(request.url).searchParams.get('path')
      expect(request.headers.get('content-type')).toBe('application/json')
      body = await request.json()
      return HttpResponse.json({ action: 'copy', target_scope: 'shared', new_relative_path: 'archive/notes.md' })
    }))
    renderPage(); await openFolder()
    fireEvent.contextMenu(screen.getByRole('treeitem', { name: 'notes.md' }))
    fireEvent.click(screen.getByRole('menuitem', { name: '复制' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(body).toBeUndefined()
    expect(screen.getByText('待粘贴副本：notes.md')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('treeitem', { name: '共享' }))
    fireEvent.click(await screen.findByRole('treeitem', { name: 'archive' }))
    await screen.findByText('此文件夹为空')
    fireEvent.contextMenu(screen.getByRole('listbox', { name: '当前目录' }))
    fireEvent.click(screen.getByRole('menuitem', { name: '粘贴' }))
    await waitFor(() => expect(body).toEqual({ action: 'copy', target_scope: 'shared', target_path: 'archive/notes.md', auto_rename: true }))
    expect(sourcePath).toBe('projects/design/drafts/notes.md')
    await screen.findByText('知识条目已复制')
  })

  it('文件列表全选可批量复制，搜索框和正文编辑器保留原生快捷键', async () => {
    const bodies: Array<{ path: string; body: unknown }> = []
    server.use(http.patch('/api/users/kesepain/knowledge/user/entry', async ({ request }) => {
      bodies.push({ path: new URL(request.url).searchParams.get('path')!, body: await request.json() })
      return HttpResponse.json({ target_scope: 'shared', new_relative_path: `archive/${bodies.length}.md` })
    }))
    renderPage()
    fireEvent.click(await screen.findByRole('treeitem', { name: '用户' }))
    await screen.findByRole('option', { name: 'projects' })
    const list = screen.getByRole('listbox', { name: '当前目录' })
    fireEvent.keyDown(list, { key: 'a', ctrlKey: true })
    expect(within(screen.getByRole('listbox')).getAllByRole('option', { selected: true })).toHaveLength(2)
    fireEvent.keyDown(screen.getByRole('listbox'), { key: 'c', ctrlKey: true })
    expect(screen.getByText('待粘贴副本：2 个条目')).toBeInTheDocument()
    const search = screen.getByRole('searchbox')
    expect(fireEvent.keyDown(search, { key: 'x', ctrlKey: true })).toBe(true)
    expect(fireEvent.keyDown(search, { key: 'v', ctrlKey: true })).toBe(true)
    fireEvent.click(screen.getByRole('treeitem', { name: '共享' }))
    fireEvent.click(await screen.findByRole('treeitem', { name: 'archive' }))
    await screen.findByText('此文件夹为空')
    fireEvent.keyDown(screen.getByRole('listbox'), { key: 'v', ctrlKey: true })
    await waitFor(() => expect(bodies).toHaveLength(2))
    expect(bodies.map(item => item.path).sort()).toEqual(['empty', 'projects'])
    expect(bodies.every(item => (item.body as { target_scope: string }).target_scope === 'shared')).toBe(true)
    await screen.findByText('知识条目已复制')
  })

  it('从知识库页面复制后，侧边栏可以继续粘贴', async () => {
    let body: unknown
    server.use(http.patch('/api/users/kesepain/knowledge/user/entry', async ({ request }) => {
      body = await request.json()
      return HttpResponse.json({ target_scope: 'shared', new_relative_path: 'archive/notes.md' })
    }))
    const page = renderPage()
    await openFolder()
    const source = screen.getByRole('treeitem', { name: 'notes.md' })
    fireEvent.keyDown(source, { key: 'c', ctrlKey: true })
    page.unmount()
    const client = new QueryClient()
    render(<QueryClientProvider client={client}><KnowledgeReferenceDrawer open user="kesepain"
      roots={roots} directories={directories} documents={documents}
      onClose={vi.fn()} onReference={vi.fn()} onReferenceDirectory={vi.fn()} /></QueryClientProvider>)
    expect(screen.getByText('待粘贴副本：notes.md')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('treeitem', { name: '共享' }))
    const target = screen.getByRole('treeitem', { name: 'archive' })
    fireEvent.contextMenu(target)
    fireEvent.click(screen.getByRole('menuitem', { name: '粘贴' }))
    await waitFor(() => expect(body).toEqual({ action: 'copy', target_scope: 'shared', target_path: 'archive/notes.md', auto_rename: true }))
  })

  it('删除文件夹先说明删除范围，取消时不发请求', async () => {
    const remove = vi.fn()
    server.use(http.delete('/api/users/kesepain/knowledge/user/entry', () => { remove(); return HttpResponse.json({ deleted: true }) }))
    renderPage(); await openFolder()
    fireEvent.contextMenu(screen.getByRole('treeitem', { name: 'design' }))
    fireEvent.click(screen.getByRole('menuitem', { name: '删除' }))
    const dialog = await screen.findByRole('dialog', { name: '删除此文件夹？' })
    expect(within(dialog).getByText('将永久删除此文件夹及其全部内容。')).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: '取消' }))
    expect(remove).not.toHaveBeenCalled()
  })

  it('搜索展开匹配路径，选中文件按需加载，取消放弃仍保留未保存正文', async () => {
    renderPage()
    fireEvent.input(await screen.findByRole('searchbox'), { target: { value: 'drafts/notes' } })
    fireEvent.click(await screen.findByRole('treeitem', { name: 'notes.md' }))
    await screen.findByText('知识正文')
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    const editor = await screen.findByRole('textbox', { name: '知识文件内容' })
    fireEvent.input(editor, { target: { value: '未保存的正文' } })
    fireEvent.input(screen.getByRole('searchbox'), { target: { value: '' } })
    fireEvent.click(screen.getByRole('treeitem', { name: 'empty' }))
    const dialog = await screen.findByRole('dialog', { name: '放弃未保存的修改？' })
    fireEvent.click(within(dialog).getByRole('button', { name: '取消' }))
    expect(editor).toHaveValue('未保存的正文')
  })

  it('知识库媒体复用文件预览、放大及原文件下载，未知格式也可见且不可文本编辑', async () => {
    const files = ['movie.mp4', 'picture.png', 'archive.zip'].map(relative_path => ({
      scope: 'shared', relative_path, title: relative_path, size: 64, updated_at: 1, active_for_main_agent: true,
    }))
    const textReads = vi.fn()
    server.use(http.get('/api/users/kesepain/knowledge/shared/document', () => {
      textReads()
      return HttpResponse.json({ content: 'should not load binary as text' })
    }))
    renderPage(files)
    fireEvent.click(await screen.findByRole('treeitem', { name: '共享' }))
    fireEvent.click(await screen.findByRole('treeitem', { name: 'movie.mp4' }))
    await waitFor(() => expect(document.querySelector('.knowledge-preview-panel video')).toBeInTheDocument())
    expect(document.querySelector('video')).toHaveAttribute('controls')
    expect(document.querySelector('video')?.getAttribute('src')).toBe('/api/users/kesepain/knowledge/shared/preview?path=movie.mp4')
    expect(screen.getByRole('link', { name: '下载' })).toHaveAttribute('href', '/api/users/kesepain/knowledge/shared/download?path=movie.mp4')
    expect(screen.getByRole('button', { name: '编辑' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '放大预览' }))
    expect(within(screen.getByRole('dialog', { name: '预览 movie.mp4' })).getByRole('link', { name: '下载' })).toBeInTheDocument()
    fireEvent.keyDown(document, { key: 'Escape' })
    fireEvent.click(screen.getByRole('treeitem', { name: 'picture.png' }))
    expect(await screen.findByRole('img', { name: 'picture.png' })).toHaveAttribute('src', '/api/users/kesepain/knowledge/shared/preview?path=picture.png')
    fireEvent.click(screen.getByRole('treeitem', { name: 'archive.zip' }))
    expect(await screen.findByText('此格式暂不支持预览')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: '下载' })).toHaveAttribute('download', 'archive.zip')
    expect(textReads).not.toHaveBeenCalled()
  })

  it.each(['md', 'txt'])('%s 默认只请求预览，主动编辑才读取正文并保留未保存的预览', async ext => {
    const textReads = vi.fn()
    server.use(http.get('/api/users/kesepain/knowledge/shared/document', () => {
      textReads()
      return HttpResponse.json({ content: '# 原始正文' })
    }))
    renderPage([{ ...documents[1], relative_path: `note.${ext}` }])
    fireEvent.click(await screen.findByRole('treeitem', { name: '共享' }))
    fireEvent.click(await screen.findByRole('treeitem', { name: `note.${ext}` }))
    await screen.findByText('测试内容', { exact: false })
    expect(screen.getByRole('button', { name: '预览' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.queryByRole('textbox', { name: '知识文件内容' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '保存' })).not.toBeInTheDocument()
    expect(textReads).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: '编辑' }))
    const editor = await screen.findByRole('textbox', { name: '知识文件内容' })
    expect(editor).toHaveValue('# 原始正文')
    expect(textReads).toHaveBeenCalledTimes(1)
    fireEvent.input(editor, { target: { value: '# 未保存的新正文' } })
    fireEvent.click(screen.getByRole('button', { name: '预览' }))
    expect(await screen.findByRole('heading', { name: '未保存的新正文' })).toBeInTheDocument()
    expect(textReads).toHaveBeenCalledTimes(1)
  })

  it('运行状态更新不清空知识预览，显式重新读取即使元数据没变也刷新正文', async () => {
    let reads = 0
    server.use(http.get('/api/users/kesepain/knowledge/user/preview', () => HttpResponse.text(`# 正文版本 ${++reads}`)))
    const page = renderPage()
    await openFolder()
    fireEvent.click(screen.getByRole('treeitem', { name: 'notes.md' }))
    const heading = await screen.findByRole('heading', { name: '正文版本 1' })
    for (const running of [true, true, true, false]) {
      page.updateRun(running)
      expect(heading).toBeInTheDocument()
      expect(screen.queryByText('正在读取文件…')).not.toBeInTheDocument()
    }
    expect(reads).toBe(1)
    fireEvent.click(screen.getByRole('button', { name: '重新读取' }))
    expect(await screen.findByRole('heading', { name: '正文版本 2' })).toBeInTheDocument()
    expect(reads).toBe(2)
  })

  it('同一文件重新进入编辑时读取最新正文，不复用上一次的编辑缓存', async () => {
    let content = '第一版'
    server.use(http.get('/api/users/kesepain/knowledge/shared/document', () => HttpResponse.json({ content })))
    renderPage([documents[1]])
    fireEvent.click(await screen.findByRole('treeitem', { name: '共享' }))
    for (const version of ['第一版', '外部已更新']) {
      content = version
      fireEvent.click(await screen.findByRole('treeitem', { name: 'notes.md' }))
      await screen.findByText('测试内容', { exact: false })
      fireEvent.click(screen.getByRole('button', { name: '编辑' }))
      expect(await screen.findByRole('textbox', { name: '知识文件内容' })).toHaveValue(version)
    }
  })

  it('JSON 只预览，不开放编辑或读取编辑接口', async () => {
    const textReads = vi.fn()
    server.use(
      http.get('/api/users/kesepain/knowledge/shared/preview', () => HttpResponse.text('{"value":1}')),
      http.get('/api/users/kesepain/knowledge/shared/document', () => {
        textReads()
        return HttpResponse.json({ content: '{}' })
      }),
    )
    renderPage([{ ...documents[1], relative_path: 'data.json' }])
    fireEvent.click(await screen.findByRole('treeitem', { name: '共享' }))
    fireEvent.click(await screen.findByRole('treeitem', { name: 'data.json' }))
    await screen.findByText(/"value"/)
    const edit = screen.getByRole('button', { name: '编辑' })
    expect(edit).toBeDisabled()
    fireEvent.click(edit)
    expect(screen.queryByRole('textbox', { name: '知识文件内容' })).not.toBeInTheDocument()
    expect(textReads).not.toHaveBeenCalled()
  })
})
