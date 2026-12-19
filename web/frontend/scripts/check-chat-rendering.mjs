import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { preview } from 'vite'
import { cardHistory } from '../src/test/cardHistory.ts'

// With Chrome and Playwright installed: npm run build, then node scripts/check-chat-rendering.mjs.
// Set PLAYWRIGHT_MODULE to the package's absolute path if it is installed outside this project.
const { chromium } = createRequire(import.meta.url)(process.env.PLAYWRIGHT_MODULE || 'playwright')
const root = fileURLToPath(new URL('..', import.meta.url))
const logo = fileURLToPath(new URL('../dist/kemo-agent.jpg', import.meta.url))
const user = 'rendering-fixture'
const sessionId = 'chat-rendering'
const userPath = '/api/users/' + user
const sessionPath = userPath + '/sessions/' + sessionId
const session = { session_id: sessionId, state: 'open', run_state: 'idle', title: '网页渲染验收', integration_count: 3 }
const fence = (widget) => '```kemo-widget\n' + JSON.stringify(widget) + '\n```'
const tableWidget = fence({
  schema_version: 1, id: 'grouped-table', component: 'data-table',
  fallback_text: '季度明细见表。',
  props: {
    title: '季度明细',
    columns: [
      { key: 'name', label: '项目' }, { key: 'region', label: '地区' },
      { key: 'q1', label: '一季度', group: '上半年' }, { key: 'q2', label: '二季度', group: '上半年' },
    ],
    rows: [
      ['项目 A', '华东', 10, 3],
      ['项目 B', '华北', 2, 9],
      ...Array.from({ length: 22 }, (_, i) => [
        '项目 ' + (i + 3) + '·订单与库存明细'.repeat(8), '区域汇总与渠道分类'.repeat(8),
        '一季度指标附注'.repeat(8), '二季度指标附注'.repeat(8),
      ]),
    ],
    page_size: 24,
  },
})
const documentWidget = fence({
  schema_version: 1, id: 'docs', component: 'file-list',
  props: { title: '交接包文件', files: [
    { name: 'README.md', url: userPath + '/files/download/download?path=' + encodeURIComponent('交接包/README.md') },
  ] },
})
const wideDiagram = ['```mermaid', 'flowchart LR',
  Array.from({ length: 16 }, (_, i) => 'N' + i + '[步骤 ' + (i + 1) + ']').join(' --> '), '```'].join('\n')
const graphWidget = fence({
  schema_version: 1, id: 'function-plot', component: 'interactive-visual',
  props: { kind: 'function', coefficients: [1, 0, 0], x_range: [-4, 4] },
})
const todoGoal = '核对源文件、汇总季度明细、检查正式产物并记录证据。'.repeat(10)
const todoTitle = '复核季度明细和验收报告，按交付范围逐一核对文件。'.repeat(6)
const todoReason = '替代原因：' + '这项检查已并入季度汇总验收，原记录保留供对照查阅。'.repeat(9)
const todo = {
  run_id: 'run_2', integration_id: 'i_2', goal: todoGoal, goal_revision: 1, revision: 3,
  mode: 'assisted', needs_review: false, finished: true, run_status: 'completed',
  gate_reason: null, waiting_for_guidance: false, end_reason: null,
  items: Array.from({ length: 24 }, (_, i) => ({
    id: String(i), title: i === 0 ? todoTitle : '步骤 ' + (i + 1), required: true,
    status: i === 0 ? 'superseded' : 'completed', reason: i === 0 ? todoReason : '',
    verification: 'unverified', evidence: [],
  })),
}
const history = cardHistory({
  user, session_id: sessionId,
  messages: [
    { role: 'user', content: '查看计算说明' },
    { role: 'assistant', content: ['**函数曲线**。第一条[^1]：$y=x^2$。', '$$\n\\sum_{i=1}^3 i = 6\n$$', graphWidget, documentWidget, '[下载交付包](tmp/交付%20+%201.zip)', wideDiagram, '[^1]: 第一个来源'].join('\n\n') },
    { role: 'user', content: '查看季度明细' },
    { role: 'assistant', content: '正在核对季度数据。', level: 'interim' },
    { role: 'assistant', content: ['第二条[^1]。', tableWidget, '[^1]: 第二个来源'].join('\n\n') },
    { role: 'user', content: '核对发布产物' },
    { role: 'assistant', content: '先检查构建日志。', level: 'interim' },
    { role: 'assistant', content: '构建产物已生成，发布尚未完成。', level: 'interim' },
  ],
  integrations: [1, 2, 3].map(integration_number => ({
    integration_number, response_closed: true, status: integration_number === 3 ? 'limited' : 'completed',
    has_todo: integration_number >= 2,
  })),
})

const fixtures = {
  'GET /api/auth/status': {
    enabled: false, authenticated: true, stage: 'none', requires_both: false,
    methods: { token: false, password: false }, session_cookie_configured: false,
  },
  'GET /api/health': { status: 'ok', service: 'kemo-agent-web', version: 1 },
  'GET /api/version': { name: 'kemo-agent', version: '2.2.0', schema_version: 1, compatibility: {}, components: [], read_only: true },
  'GET /api/users': { users: [{ name: user }] },
  ['GET ' + userPath + '/sessions']: { user, source: 'web', sessions: [session] },
  ['GET ' + userPath + '/preferences']: { user, appearance: { theme: 'light', font_size: 'medium', language: 'zh-CN' } },
  ['GET ' + userPath + '/overview']: {
    user, session_id: sessionId, context: { usage: {}, limit: 384000, percent: 0, integration_count: 3 },
    provider: { type: 'chat', model: '', configured: false },
    counts: { sessions: 1, knowledge_documents: 0, enabled_tools: 0, enabled_agents: 0, active_tasks: 0 },
    agents: [], activities: [], active_plan: null,
  },
  ['GET ' + userPath + '/background/status']: { user, available: false, settings: { enabled: false } },
  ['GET ' + userPath + '/runtime/status']: {
    user, schema_version: 1, included_sections: ['tokens'],
    api: { type: 'chat', model: '', configured: false },
    context: { percent: 0, used_tokens: 0, max_tokens: 384000 },
    tokens: {
      date: '2026-12-11', timezone: 'Asia/Shanghai', sent_tokens: 0, received_tokens: 0,
      total_tokens: 0, cached_tokens: 0, cache_rate: 0, request_count: 0, estimated: false, trend: [],
    },
    prompt: { content: '', total_chars: 0, estimated_tokens: 0, components: [] },
    message_routes: { summary: { connected_transports: 0, total_transports: 0 }, routes: [] },
    system_cron: { tracking: 'execution_log', tasks: [], executions: [] },
    congestion: {
      provider: { active_requests: 0, max_requests: 1, available_requests: 1, waiting_estimate: 0 },
      web: { active_chats: 0, max_chats: 1, pending_chats: 0, max_pending: 1 },
      message_router: { active_workers: 0, max_workers: 1, queued_messages: 0, max_queued: 1 },
    },
  },
  ['GET ' + userPath + '/tasks']: {
    user, summary: { active_plans: 0, waiting_plans: 0, enabled_crons: 0, completed_plans: 0 },
    plans: [], cron_tasks: [], executions: [],
  },
  ['POST ' + sessionPath + '/lease']: { user, source: 'web', session_id: sessionId, leased: true, active_clients: 1 },
  ['POST ' + sessionPath + '/lease/release']: { user, source: 'web', session_id: sessionId, released: true, active_clients: 0 },
  ['GET ' + sessionPath + '/history']: history,
  ['GET ' + sessionPath + '/run']: { run: null },
  ['GET ' + sessionPath + '/todo']: { board: null },
  ['GET ' + sessionPath + '/decisions']: { user, source: 'web', session_id: sessionId, enabled: false, revision: 0, decisions: [] },
}

async function checkFootnotes(page, replies) {
  const ids = []
  for (const [i, source] of ['第一个来源', '第二个来源'].entries()) {
    const reply = replies.nth(i)
    const ref = reply.locator('a[data-footnote-ref]')
    const { id, hash, description, back } = await ref.evaluate(link => {
      const owner = link.closest('article')
      const target = document.getElementById(link.hash.slice(1))
      const heading = document.getElementById(link.getAttribute('aria-describedby'))
      if (!owner?.contains(target) || !target.closest('[data-footnotes]')?.contains(heading)) {
        throw new Error('Footnote or its accessible description escaped the reply')
      }
      return { id: link.id, hash: link.hash, description: heading.textContent, back: target.textContent }
    })
    assert.equal(description, '脚注')
    assert.ok(back.includes(source), back)
    await ref.click()
    await page.waitForFunction(value => document.querySelector(':target')?.id === value, hash.slice(1))
    await reply.locator('a[data-footnote-backref]').click()
    await page.waitForFunction(value => document.querySelector(':target')?.id === value, id)
    ids.push(id)
  }
  assert.notEqual(...ids)
}

async function checkTable(page) {
  const scroll = page.getByRole('region', { name: '季度明细' }).getByRole('group', { name: '表格' })
  await scroll.scrollIntoViewIfNeeded()
  const headers = await scroll.locator('thead tr').evaluateAll(rows => rows.map(row =>
    Array.from(row.cells, cell => [cell.textContent.trim(), cell.rowSpan, cell.colSpan])))
  assert.deepEqual(headers, [
    [['项目', 2, 1], ['地区', 2, 1], ['上半年', 1, 2]],
    [['一季度', 1, 1], ['二季度', 1, 1]],
  ])
  const table = await scroll.evaluate(element => {
    const rows = element.querySelector('table').rows
    const cols = [rows[0].cells[0], rows[0].cells[1], ...rows[1].cells]
    const cells = [...rows[2].cells]
    const aligned = cols.every((cell, i) => (
      Math.abs(cell.getBoundingClientRect().left - cells[i].getBoundingClientRect().left) <= 1
    ))
    const head = element.querySelector('thead')
    const top = head.getBoundingClientRect().top
    element.scrollTo({ left: 120, top: 120, behavior: 'instant' })
    const chat = element.closest('.chat-scroll')
    return {
      first: cells.map(cell => cell.textContent), aligned,
      x: element.scrollLeft, y: element.scrollTop, headerShift: Math.abs(head.getBoundingClientRect().top - top),
      overflow: chat.scrollWidth - chat.clientWidth,
    }
  })
  assert.deepEqual(table.first, ['项目 A', '华东', '10', '3'])
  assert.ok(table.aligned, 'Header and data columns are misaligned')
  assert.ok(table.x > 0 && table.y > 0, 'Table did not scroll in both directions')
  assert.ok(table.headerShift <= 1, 'Table header did not stay pinned')
  assert.ok(table.overflow <= 1, 'Table overflowed the chat column')
}

async function checkGraph(reply) {
  await reply.locator('strong').filter({ hasText: /^函数曲线$/ }).waitFor()
  await reply.locator('.katex-display').waitFor()
  const diagram = reply.frameLocator('iframe[sandbox][src^="data:text/html"]')
  await diagram.locator('svg .node').first().waitFor({ state: 'attached' })
  assert.equal(await diagram.locator('svg .node').count(), 16)
  const frame = reply.locator('iframe[sandbox][title="Mermaid"]')
  const bounds = await frame.boundingBox()
  const inner = await diagram.locator('svg').first().boundingBox()
  const files = await reply.getByRole('region', { name: '交接包文件' }).boundingBox()
  const plot = await reply.getByRole('region', { name: '函数图像' }).boundingBox()
  const expand = reply.getByRole('button', { name: '放大预览 · Mermaid' })
  const box = await expand.boundingBox()
  assert.ok(files.y - plot.y - plot.height >= 10 && box.y - files.y - files.height >= 10,
    'Adjacent widgets or diagrams must keep their vertical gap')
  assert.ok(bounds.x + bounds.width < (await expand.locator('svg').boundingBox()).x, 'Expand icon overlaps diagram')
  assert.ok(bounds.height > 5 && bounds.width > bounds.height * 10, 'Wide chart lost its aspect ratio')
  assert.ok(Math.abs(bounds.height - inner.height) < 2, 'Diagram height diverged from the scaled SVG')
  await reply.getByRole('button', { name: '放大预览 · Mermaid' }).click()
  const viewer = reply.page().getByRole('dialog', { name: '放大预览' })
  const enlarged = viewer.locator('iframe')
  await enlarged.waitFor()
  const original = await enlarged.boundingBox()
  assert.ok(original.width > bounds.width * 2, 'Expanded diagram still fits the chat width')
  await viewer.getByTitle('放大图表').click()
  assert.ok((await enlarged.boundingBox()).width > original.width)
  const viewport = viewer.locator('[tabindex="0"]')
  const area = await viewport.boundingBox()
  const mouse = reply.page().mouse
  const start = await viewport.evaluate(element => element.scrollLeft)
  await mouse.move(area.x + area.width / 2, area.y + 30)
  await mouse.down()
  await mouse.move(area.x + area.width / 2 - 100, area.y + 30)
  await mouse.up()
  assert.ok(await viewport.evaluate(element => element.scrollLeft) > start, 'Expanded chart did not pan')
  await viewer.getByTitle('适应窗口').click()
  assert.ok((await enlarged.boundingBox()).width <= (await viewer.boundingBox()).width + 1)
  await reply.page().keyboard.press('Escape')
  await viewer.waitFor({ state: 'hidden' })
  await reply.locator('p .katex').waitFor()
  const graph = reply.getByRole('region', { name: '函数图像' })
  const curve = graph.locator('polyline')
  const x = graph.getByRole('slider', { name: 'x', exact: true })
  await x.fill('75')
  assert.equal(await graph.getByRole('status').textContent(), 'x = 2 · y = 4')
  const points = await curve.getAttribute('points')
  await graph.getByRole('slider', { name: 'a', exact: true }).fill('2')
  assert.notEqual(await curve.getAttribute('points'), points)
  assert.equal(await graph.getByRole('status').textContent(), 'x = 2 · y = 8')
  await graph.getByRole('button', { name: '重置参数' }).click()
  assert.equal(await graph.getByRole('status').textContent(), 'x = 0 · y = 0')
}

async function checkHistoricalTodo(page, reply) {
  const card = reply.getByRole('region', { name: 'Todo 清单' })
  const steps = card.getByRole('region', { name: 'Todo 步骤' })
  const bubble = await reply.locator('.assistant-response > .bubble').last().boundingBox()
  const rect = await card.boundingBox()
  assert.ok(Math.abs(rect.x - bubble.x) <= 1 && rect.width <= bubble.width + 1,
    'Historical Todo overflowed the reply column: ' + rect.width + ' > ' + bubble.width)
  assert.ok(rect.height <= Math.min(350, page.viewportSize().height * .39) + 1, 'Todo exceeded its height cap')

  assert.ok((await steps.boundingBox()).y + (await steps.boundingBox()).height <= rect.y + rect.height - 9,
    'Todo scrollbar runs into the bottom corners')
  const preview = (text) => page.getByRole('tooltip').filter({ hasText: text })
  await card.getByText(todoGoal, { exact: true }).hover()
  await preview(todoGoal).waitFor()
  const first = steps.locator('summary').first()
  await first.focus()
  await preview(todoTitle).waitFor()
  await first.press('Enter')
  const reason = steps.getByText(todoReason, { exact: true })
  await reason.hover()
  await preview(todoReason).waitFor()
  assert.equal(await preview(todoReason).evaluate(element => element.parentElement === document.body), true)

  const scrolled = await steps.evaluate(element => {
    element.scrollTop = element.scrollHeight
    return { top: element.scrollTop, overflow: element.scrollWidth - element.clientWidth }
  })
  assert.ok(scrolled.top > 0 && scrolled.overflow <= 1, 'Todo steps must scroll vertically without horizontal overflow')
  await steps.getByText('步骤 24', { exact: true }).click()
  assert.equal(await steps.locator('details').last().getAttribute('open'), '')
  await reply.getByRole('button', { name: '折叠处理过程' }).click()
  await card.waitFor({ state: 'hidden' })
  assert.equal(await page.getByRole('tooltip').count(), 0)
}

// Chrome may hand native downloads to the network stack outside page.route.
const zip = Buffer.from('UEsFBgAAAAAAAAAAAAAAAAAAAAAAAA==', 'base64') // empty ZIP
const zipUrl = '/api/tmp/download?path=' + encodeURIComponent('交付 + 1.zip')
const server = await preview({
  root, configFile: false, preview: { host: '127.0.0.1', port: 0 },
  plugins: [{
    name: 'download-fixture',
    configurePreviewServer({ middlewares }) {
      middlewares.use((req, res, next) => {
        if (req.url !== zipUrl) return next()
        res.setHeader('Content-Type', 'application/zip')
        res.end(zip)
      })
    },
  }],
})
try {
  const origin = 'http://127.0.0.1:' + server.httpServer.address().port
  const browser = await chromium.launch({ channel: 'chrome', ignoreDefaultArgs: ['--hide-scrollbars'] })
  try {
    const page = await browser.newPage({ viewport: { width: 1320, height: 900 }, locale: 'zh-CN', reducedMotion: 'reduce', serviceWorkers: 'block' })
    page.setDefaultTimeout(8000)
    let clipboardText
    await page.exposeFunction('recordFixtureClipboard', text => { clipboardText = text })
    await page.addInitScript(() => {
      Object.defineProperty(navigator, 'clipboard', { value: { writeText: window.recordFixtureClipboard } })
    })
    const source = await browser.newPage()
    await source.setContent('<h1>Local PDF preview</h1>')
    const pdf = await source.pdf()
    await source.close()
    const filesPath = userPath + '/files/file_upload'
    fixtures['GET ' + filesPath] = {
      user, scope: 'file_upload', path: '', search: '', root: 'users/' + user + '/file_upload',
      summary: { total_files: 1, total_dirs: 0, total_size: pdf.length },
      pagination: { page: 1, page_size: 6, total_items: 1, total_pages: 1, has_previous: false, has_next: false },
      entries: [{ name: 'sample.pdf', relative_path: 'sample.pdf', parent_path: '', extension: '.pdf',
        type: 'file', size: pdf.length, child_count: 0, updated_at: 1 }],
    }
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await page.route('**/*', async route => {
      const request = route.request()
      const url = new URL(request.url())
      if (url.origin !== origin) return route.abort()
      if (!url.pathname.startsWith('/api/')) return route.continue()
      if (url.pathname === '/api/logo') return route.fulfill({ path: logo })
      if (url.pathname === userPath + '/files/download/preview' && url.searchParams.get('path') === '交接包/README.md') {
        return route.fulfill({ contentType: 'text/markdown; charset=utf-8', body: '# 工作台文件预览验收\n\n[同级说明](./说明.md)' })
      }
      if (url.pathname === userPath + '/files/download/preview' && url.searchParams.get('path') === '交接包/说明.md') {
        return route.fulfill({ contentType: 'text/markdown; charset=utf-8', body: '# 同级文件验收' })
      }
      if (url.pathname + url.search === zipUrl) return route.continue()
      if (url.pathname === filesPath + '/preview') return route.fulfill({ contentType: 'application/pdf', body: pdf })
      if (url.pathname === userPath + '/avatar') return route.fulfill({ status: 204 })
      if (url.pathname === sessionPath + '/todo' && url.searchParams.get('integration_id') === todo.integration_id) {
        return route.fulfill({ json: { board: todo } })
      }
      if (url.pathname === sessionPath + '/todo' && url.searchParams.get('integration_id') === 'i_3') {
        return route.fulfill({ json: { board: { ...todo, run_id: 'run_3', integration_id: 'i_3',
          run_status: 'limited', gate_reason: 'no_progress_limit', items: [] } } })
      }
      const key = request.method() + ' ' + url.pathname
      if (Object.hasOwn(fixtures, key)) return route.fulfill({ json: fixtures[key] })
      errors.push('Unexpected API call: ' + key)
      return route.fulfill({ status: 404 })
    })
    try {
      await page.goto(origin + '/chat?' + new URLSearchParams({ user, session: sessionId }))
      const replies = page.locator('article.msg.is-assistant')
      await replies.nth(1).waitFor()
      await checkFootnotes(page, replies)
      await checkTable(page)
      await checkGraph(replies.first())
      const chatUrl = page.url()
      const pending = page.waitForEvent('download')
      await replies.first().getByRole('link', { name: '下载交付包' }).click()
      const download = await pending
      assert.equal(download.url(), origin + zipUrl)
      assert.equal(download.suggestedFilename(), '交付 + 1.zip')
      assert.deepEqual(await readFile(await download.path()), zip)
      await replies.first().getByRole('region', { name: '交接包文件' }).getByRole('button', { name: '查看' }).click()
      const workbench = page.getByRole('complementary', { name: '工作面板' })
      await workbench.getByRole('tab', { name: 'README.md' }).waitFor()
      await workbench.getByRole('heading', { name: '工作台文件预览验收' }).waitFor()
      const sibling = workbench.getByRole('link', { name: '同级说明' })
      assert.equal(await sibling.getAttribute('href'), userPath + '/files/download/preview?path=' + encodeURIComponent('交接包/说明.md'))
      await sibling.click()
      await workbench.getByRole('heading', { name: '同级文件验收' }).waitFor()
      assert.equal(page.url(), chatUrl)
      await workbench.getByRole('button', { name: '收起工作面板' }).click()
      await workbench.waitFor({ state: 'hidden' })
      const reply = replies.nth(1)
      assert.equal(await reply.getByRole('region', { name: 'Todo 清单' }).count(), 0)
      await reply.getByRole('button', { name: '展开处理过程' }).click()
      await reply.getByText('正在核对季度数据。').waitFor()
      const copy = reply.getByRole('button', { name: '复制智能体回复' })
      await copy.click()
      await copy.getByText('已复制').waitFor()
      assert.equal(clipboardText, '第二条[^1]。\n\n季度明细见表。\n\n[^1]: 第二个来源')
      await checkHistoricalTodo(page, reply)
      const stopped = replies.nth(2)
      const latest = stopped.getByText('构建产物已生成，发布尚未完成。')
      const older = stopped.getByText('先检查构建日志。')
      await latest.waitFor()
      assert.equal(await stopped.getByRole('status').textContent(), '受限结束 · 助手临时正文')
      assert.equal(await older.isVisible(), false)
      assert.equal(await stopped.getByRole('button', { name: '复制智能体回复' }).count(), 0)
      await stopped.getByRole('button', { name: '展开处理过程' }).click()
      await older.waitFor()
      await stopped.getByRole('region', { name: 'Todo 清单' }).waitFor()
      await stopped.getByRole('button', { name: '折叠处理过程' }).click()
      assert.equal(await latest.isVisible(), true)
      assert.equal(await page.evaluate(() => performance.getEntriesByType('resource').some(entry => entry.name.includes('/assets/catalogs-'))), false)
      fixtures['GET ' + userPath + '/preferences'].appearance.language = 'en'
      await page.goto(origin + '/chat?' + new URLSearchParams({ user, session: sessionId, localeCheck: 'en' }))
      await page.getByRole('link', { name: 'Knowledge', exact: true }).waitFor()
      assert.equal(await page.locator('html').getAttribute('lang'), 'en')
      await page.getByText('构建产物已生成，发布尚未完成。').waitFor()
      await page.goto(origin + '/files?' + new URLSearchParams({ user, session: sessionId }))
      const file = page.locator('.reference-file-main', { hasText: 'sample.pdf' })
      await file.waitFor()
      assert.equal(await page.evaluate(() => performance.getEntriesByType('resource').some(entry => entry.name.includes('/assets/vendor-pdf-'))), false)
      await file.click()
      await page.locator('.file-pdf-page canvas[data-rendered="true"]').waitFor()
      assert.deepEqual(errors, [])
    } catch (error) {
      if (errors.length) console.error(errors.join('\n'))
      throw error
    }
  } finally {
    await browser.close()
  }
} finally {
  await server.close()
}
console.log('Chat checks passed in Chrome: rendering, Mermaid zoom, workspace relative links, ZIP bytes, table scrolling, interactive plot, final-only copy, historical Todo, interim reply, lazy translations and PDF preview.')
