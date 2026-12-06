import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { expect, it } from 'vitest'
import { server } from '../test/server'
import { LicensesSettings } from './LicensesSettings'

const rows = [
  { id: 'npm-react', name: 'react', version: '19.2.7', source: 'npm', license: 'MIT', review_status: 'verified', license_text_file: 'texts/npm-react.txt' },
  { id: 'python-packaging', name: 'packaging', version: '26.4', source: 'python', license: 'Apache-2.0 OR BSD-2-Clause', review_status: 'verified', license_text_file: 'texts/python-packaging.txt' },
  { id: 'vendored-example', name: 'Example asset', version: 'sha256:example', source: 'vendored', license: null, review_status: 'pending', license_text_file: null },
].map(row => ({
  license_expression_raw: row.license,
  license_choice: null,
  repository: null,
  homepage: null,
  authors: [],
  description: null,
  modified: false,
  bundled_paths: [],
  notice_text_file: null,
  review_reason: row.review_status === 'pending' ? '尚未核实适用于当前版本的许可声明或正文。' : null,
  ...row,
}))

function renderLicenses() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><LicensesSettings /></QueryClientProvider>)
}

function mockInventory() {
  server.use(
    http.get('/licenses/manifest.json', () => HttpResponse.json({
      schema_version: 1, project_version: '2.1.0', generated_at: '2026-12-06T14:05:00Z',
      counts: { total: 3, npm: 1, python: 1, vendored: 1, pending_review: 1 },
      python_environment: { version: '3.13.15', platform: 'Windows AMD64' },
    })),
    http.get('/licenses/components.json', () => HttpResponse.json({ schema_version: 1, components: rows })),
  )
}

it('filters the inventory and fetches the plain license text only after expansion', async () => {
  mockInventory()
  const requests: string[] = []
  const text = 'Copyright Example\n\n<script>literal license text</script>'
  server.use(http.get('/licenses/texts/:name', ({ params }) => {
    requests.push(String(params.name))
    return HttpResponse.text(text)
  }))
  renderLicenses()
  expect(await screen.findByText('3 个匹配组件')).toBeInTheDocument()
  expect(screen.getByText('待复核项').nextElementSibling).toHaveTextContent('1')
  expect(screen.getByRole('link', { name: '下载第三方声明' })).toHaveAttribute('download')
  const search = screen.getByRole('searchbox', { name: '搜索组件' })
  for (const [keyword, count] of [['ReAcT', 1], ['26.4', 1], ['bsd-2-clause', 1], ['no-such-component', 0]]) {
    fireEvent.change(search, { target: { value: keyword } })
    expect(screen.getByText(`${count} 个匹配组件`)).toBeInTheDocument()
  }
  fireEvent.click(screen.getByRole('button', { name: '清除筛选' }))
  const source = screen.getByRole('combobox', { name: '组件来源' })
  fireEvent.change(source, { target: { value: 'python' } })
  expect(screen.getByText('1 个匹配组件')).toBeInTheDocument()
  const license = screen.getByRole('combobox', { name: '许可证筛选' })
  fireEvent.change(license, { target: { value: 'MIT' } })
  expect(screen.getByText('没有匹配的组件。')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: '清除筛选' }))
  expect(source).toHaveValue('')
  expect(license).toHaveValue('')
  expect(requests).toEqual([])
  const detail = screen.getByText('react', { selector: 'strong' }).closest('details')!
  fireEvent.click(within(detail).getByText('react'))
  const body = await screen.findByLabelText('react 19.2.7')
  expect(body.tagName).toBe('PRE')
  expect(body.textContent).toBe(text)
  expect(body.querySelector('script')).toBeNull()
  expect(requests).toEqual(['npm-react.txt'])
})

it('shows an explicit error when the server returns the SPA instead of the text asset', async () => {
  mockInventory()
  server.use(http.get('/licenses/texts/npm-react.txt', () => HttpResponse.html('<title>Kemo</title>')))
  renderLicenses()
  fireEvent.click(await screen.findByText('react', { selector: 'strong' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('无法读取 react 19.2.7 的许可资料。')
  expect(screen.queryByLabelText('react 19.2.7')).not.toBeInTheDocument()
})
