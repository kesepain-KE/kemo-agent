import { fireEvent, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Outlet, Route, Routes } from 'react-router-dom'
import { http, HttpResponse } from 'msw'
import { expect, it } from 'vitest'
import { server } from '../test/server'
import type { ShellOutletContext } from '../components/appShellTypes'
import type { FileListEntry } from '../types/api'
import { FilesPage } from '../pages/FilesPage'

const endpoint = '/api/users/alice/files/file_upload'
const folder: FileListEntry = {
  type: 'directory', name: '研究资料', relative_path: '研究资料', parent_path: '',
  extension: '', size: 0, child_count: 1, updated_at: 1,
}
const file: FileListEntry = {
  type: 'file', name: '研究笔记.md', relative_path: '研究笔记.md', parent_path: '',
  extension: '.md', size: 64, child_count: 0, updated_at: 1,
}

function response(entries: FileListEntry[], searchTruncated = false) {
  return HttpResponse.json({
    root: 'users/alice/file_upload',
    summary: { total_files: 10_000, total_dirs: 1, total_size: 64, truncated: true },
    search_truncated: searchTruncated,
    pagination: { page: 1, page_size: 6, total_items: entries.length, total_pages: 1 },
    entries,
  })
}

function renderFiles() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const context = { user: 'alice', sessionId: 's1', chatRunning: false } as ShellOutletContext
  return render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/files']}>
    <Routes><Route element={<Outlet context={context} />}><Route path="/files" element={<FilesPage />} /></Route></Routes>
  </MemoryRouter></QueryClientProvider>)
}

it('在当前空间搜索文件和文件夹，且可以打开命中的目录', async () => {
  const searches: string[] = []
  server.use(http.get(endpoint, ({ request }) => {
    const params = new URL(request.url).searchParams
    const search = params.get('search')
    if (search) searches.push(search)
    if (params.get('path') === folder.relative_path) {
      return response([{ ...file, name: '目录内文件.md', relative_path: '研究资料/目录内文件.md', parent_path: '研究资料' }])
    }
    return response(search ? [folder, file] : [])
  }))
  renderFiles()
  expect(await screen.findByText(/空间统计不完整/)).toBeInTheDocument()
  const input = screen.getByRole('searchbox', { name: '在此空间搜索文件或文件夹' })
  fireEvent.change(input, { target: { value: '研' } })
  fireEvent.change(input, { target: { value: '研究' } })
  const foundFolder = await screen.findByRole('button', { name: '研究资料 1 个子项' })
  expect(screen.getByRole('button', { name: '研究笔记.md 研究笔记.md' })).toBeInTheDocument()
  expect(screen.queryByText('搜索未覆盖全部条目，结果可能不完整。')).not.toBeInTheDocument()
  expect(searches).toEqual(['研究'])

  fireEvent.click(foundFolder)
  expect(input).toHaveValue('')
  expect(await screen.findByText('目录内文件.md')).toBeInTheDocument()
})

it('搜索未扫完时不会把零命中显示为没有匹配项', async () => {
  server.use(http.get(endpoint, ({ request }) => response([], Boolean(new URL(request.url).searchParams.get('search')))))
  renderFiles()
  fireEvent.change(screen.getByRole('searchbox'), { target: { value: '未命中' } })
  expect(await screen.findByRole('status')).toHaveTextContent('搜索未覆盖全部条目')
  expect(screen.getByText('已扫描的范围内未找到匹配项')).toBeInTheDocument()
  expect(screen.queryByText('没有匹配的文件或文件夹')).not.toBeInTheDocument()
})
