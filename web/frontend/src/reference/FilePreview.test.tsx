import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Blob as NodeBlob } from 'node:buffer'
import { server } from '../test/server'
import { FilePreview, fileKind } from './FilePreview'
import { KnowledgeFilePreview } from './KnowledgeFilePreview'
import { useWorkspaceStore } from '../store/workspace'
import { workspaceFileSource } from '../components/workspace/workspaceFileLink'
import type { FileListEntry } from '../types/api'

vi.mock('./PdfDocumentPreview', () => ({
  default: ({ url, name }: { url: string; name: string }) =>
    <div role="document" aria-label={`PDF 预览 ${name}`} data-url={url} />,
}))
const file = (name: string): FileListEntry => ({
  name, relative_path: name, parent_path: '', extension: `.${name.split('.').pop()}`,
  type: 'file', size: 64, child_count: 0, updated_at: 1728000000,
})

describe('文件空间右侧及放大预览', () => {
  beforeEach(() => {
    // jsdom's AbortSignal and Blob differ from Node's fetch/stream realm.
    const fetch = globalThis.fetch
    vi.spyOn(globalThis, 'fetch').mockImplementation((input, options) => fetch(input, { ...options, signal: undefined }))
    vi.stubGlobal('Blob', NodeBlob)
  })
  afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })
  it.each(['png', 'svg', 'avif', 'mp4', 'webm', 'mp3', 'wav', 'pdf', 'ppt', 'pptx', 'doc', 'docx',
    'xls', 'xlsx', 'odt', 'ods', 'odp', 'rtf', 'json', 'md', 'txt', 'csv'])('%s 有对应预览类型', ext => {
    expect(fileKind(file(`sample.${ext}`))).not.toBe('file')
  })

  it.each([['png', 20], ['mp4', 1024], ['mkv', 1024], ['avi', 1024]] as const)(
    '已登记的 %s 原件可按装载上限预览', (ext, mib) => {
      const source = { previewUrl: '/preview', downloadUrl: '/download', workspacePath: '', nativeMedia: true }
      const view = render(<FilePreview file={{ ...file(`sample.${ext}`), size: mib * 1024 * 1024 }}
        source={source} user="alice" onClose={() => {}} />)
      expect(view.container.querySelector(ext === 'png' ? 'img' : 'video')).toHaveAttribute('src', '/preview')
      expect(screen.queryByRole('alert')).toBeNull()
    })

  it('Markdown 完整渲染，放大与内联内容相同，Escape 关闭并恢复焦点', async () => {
    let reads = 0
    server.use(http.get('/api/users/kesepain/files/file_upload/preview', () => {
      reads++
      return HttpResponse.text('# 完整文档\n\n**正文格式**\n\n- 内容一\n- 内容二\n\n末尾完整内容')
    }))
    render(<FilePreview file={file('readme.md')} user="kesepain" area="file_upload" onClose={() => {}} />)
    expect(await screen.findByRole('heading', { name: '完整文档' })).toBeInTheDocument()
    expect(screen.getByText('正文格式').tagName).toBe('STRONG')
    expect(screen.getByText('末尾完整内容')).toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    const button = screen.getByRole('button', { name: '放大预览' })
    button.focus()
    fireEvent.click(button)
    const dialog = screen.getByRole('dialog', { name: '预览 readme.md' })
    expect(within(dialog).getByRole('heading', { name: '完整文档' })).toBeInTheDocument()
    expect(reads).toBe(1)
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(button).toHaveFocus()
  })

  it('知识正文和放大预览按文档目录解析上级、同级和子目录，不把站点首页当成文件', async () => {
    const path = '前端设计/05-组件与页面模式/README.md'
    const prefix = '/api/users/kesepain/knowledge/user/'
    const apiPath = (file: string) => prefix + 'preview?path=' + encodeURIComponent('前端设计/' + file)
    server.use(http.get(prefix + 'preview', () => HttpResponse.text(
      '[入口](../README.md) [检索](../交互式知识库.html) [片段](./clips/示例.mp4) [压缩包](../素材.zip) [越界](../../../notes.md) ![缩图](./图片/示例.png)',
    )))
    render(<KnowledgeFilePreview document={{ scope: 'user', relative_path: path, size: 100, title: '页面模式', updated_at: 2, active_for_main_agent: true }}
      user="kesepain" onClose={() => {}} />)
    expect(await screen.findByRole('link', { name: '入口' })).toHaveAttribute('href', apiPath('README.md'))
    expect(screen.getByRole('link', { name: '检索' })).toHaveAttribute('href', apiPath('交互式知识库.html'))
    expect(screen.getByRole('link', { name: '压缩包' })).toHaveAttribute('href', prefix + 'download?path=' + encodeURIComponent('前端设计/素材.zip'))
    expect(screen.queryByRole('link', { name: '越界' })).not.toBeInTheDocument()
    expect(screen.getByAltText('缩图')).toHaveAttribute('src', apiPath('05-组件与页面模式/图片/示例.png'))
    fireEvent.click(screen.getByRole('button', { name: '放大预览' }))
    const clip = within(screen.getByRole('dialog')).getByRole('link', { name: '片段' })
    expect(clip).toHaveAttribute('href', apiPath('05-组件与页面模式/clips/示例.mp4'))
    fireEvent.click(clip)
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(useWorkspaceStore.getState().users.kesepain.tabs.at(-1)).toMatchObject({ title: '示例.mp4' })
  })

  it('消息附件中的相对文档不串到用户上传目录', async () => {
    const prefix = '/api/users/kesepain/message/modules/onebot/files/preview'
    server.use(http.get(prefix, () => HttpResponse.text('[同级](./other.md)')))
    const source = workspaceFileSource('kesepain', { area: 'message', module: 'onebot', root: 'attachments', path: 'docs/a.md' })
    render(<FilePreview file={file('a.md')} user="kesepain" source={source} onClose={() => {}} />)
    expect(await screen.findByRole('link', { name: '同级' })).toHaveAttribute('href', prefix + '?path=docs%2Fother.md')
  })

  it('读取中等价文件不打断请求，修改时间、大小或来源变化才重新读取', async () => {
    let reads = 0
    server.use(http.get('/api/users/kesepain/files/:area/preview', ({ params }) =>
      HttpResponse.text(`# ${params.area} ${++reads}`)))
    const view = (updated_at: number, size: number, area: 'file_upload' | 'download' = 'file_upload') =>
      <FilePreview file={{ ...file('notes.md'), updated_at, size }} user="kesepain" area={area} onClose={() => {}} />
    const { rerender } = render(view(1, 64))
    const signal = vi.mocked(fetch).mock.calls[0][1]?.signal
    rerender(view(1, 64))
    expect(signal?.aborted).toBe(false)
    await screen.findByRole('heading', { name: 'file_upload 1' })
    rerender(view(2, 64))
    expect(signal?.aborted).toBe(true)
    await screen.findByRole('heading', { name: 'file_upload 2' })
    rerender(view(2, 90))
    await screen.findByRole('heading', { name: 'file_upload 3' })
    rerender(view(2, 90, 'download'))
    await screen.findByRole('heading', { name: 'download 4' })
    expect(reads).toBe(4)
  })

  it('JSON 格式化而普通文本保留换行；HTML 不执行', async () => {
    server.use(http.get('/api/tmp/preview', () => HttpResponse.text('{"first":1,"second":[2,3]}')))
    const { unmount } = render(<FilePreview file={file('data.json')} user="kesepain" area="tmp" onClose={() => {}} />)
    await waitFor(() => expect(document.querySelector('pre code')).toHaveTextContent('"second"'))
    expect(document.querySelector('pre code')?.textContent).toContain('\n  "first": 1,')
    unmount()
    server.use(http.get('/api/tmp/preview', () => HttpResponse.text('<script>alert(1)</script>\nsecond line')))
    render(<FilePreview file={file('notes.txt')} user="kesepain" area="tmp" onClose={() => {}} />)
    await waitFor(() => expect(document.querySelector('pre code')?.textContent).toContain('\nsecond line'))
    expect(document.querySelector('.file-detail-body script')).toBeNull()
  })

  it('Office 转换后使用 PDF，放大不重复获取，卸载释放预览 URL', async () => {
    const create = vi.fn(() => 'blob:document-preview'), revoke = vi.fn()
    vi.stubGlobal('URL', class extends URL {
      static createObjectURL = create
      static revokeObjectURL = revoke
    })
    try {
      let reads = 0
      server.use(http.get('/api/users/kesepain/files/file_upload/preview', () => {
        reads++
        return new HttpResponse('%PDF-1.7\npreview', { headers: { 'Content-Type': 'application/pdf' } })
      }))
      const view = () => <FilePreview file={file('slides.pptx')} user="kesepain" area="file_upload" onClose={() => {}} />
      const { unmount, rerender } = render(view())
      expect(await screen.findByRole('document', { name: 'PDF 预览 slides.pptx' })).toHaveAttribute('data-url', 'blob:document-preview')
      fireEvent.click(screen.getByRole('button', { name: '放大预览' }))
      expect(await within(screen.getByRole('dialog')).findByRole('document', { name: 'PDF 预览 slides.pptx' })).toBeInTheDocument()
      rerender(view())
      expect(revoke).not.toHaveBeenCalled()
      expect(create).toHaveBeenCalledTimes(1)
      expect(reads).toBe(1)
      unmount()
      expect(revoke).toHaveBeenCalledWith('blob:document-preview')
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('预览失败可重试，超大文件不请求并保留下载入口', async () => {
    server.use(http.get('/api/users/kesepain/files/file_upload/preview',
      () => HttpResponse.json({ error: { message: '文档损坏' } }, { status: 400 })))
    const { unmount } = render(<FilePreview file={file('broken.txt')} user="kesepain" area="file_upload" onClose={() => {}} />)
    expect(await screen.findByRole('alert')).toHaveTextContent('文档损坏')
    server.use(http.get('/api/users/kesepain/files/file_upload/preview', () => HttpResponse.text('recovered')))
    fireEvent.click(screen.getByRole('button', { name: '重试预览' }))
    expect(await screen.findByText('recovered')).toBeInTheDocument()
    unmount()
    render(<FilePreview file={{ ...file('huge.txt'), size: 5 * 1024 * 1024 }}
      user="kesepain" area="file_upload" onClose={() => {}} />)
    expect(await screen.findByRole('alert')).toHaveTextContent('超过预览上限')
    expect(screen.getByRole('link', { name: '下载' })).toHaveAttribute('download', 'huge.txt')
  })
})
